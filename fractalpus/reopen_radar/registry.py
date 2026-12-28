"""Atomic JSONL registry and autonomic trigger evaluator for Reopen Radar."""

from __future__ import annotations

from collections.abc import Sequence
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from fractalpus.reopen_radar.models import (
    DEFAULT_STORE_REL,
    VALID_STATUSES,
    EvaluationReport,
    RadarHypothesis,
    TriggerCondition,
    TriggerReceipt,
    WavePlanningAlert,
    make_receipt_id,
    utc_now_iso,
)
from fractalpus.reopen_radar.telemetry import collect_telemetry_snapshot


def _resolve_store_path(store_path: Path | str | None, repo_root: Path | None) -> Path:
    if store_path is None:
        base = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
        return base / DEFAULT_STORE_REL
    raw = Path(store_path)
    if raw.is_absolute():
        return raw.resolve()
    base = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    candidate = (base / raw).resolve()
    try:
        candidate.relative_to(base)
    except ValueError as exc:
        raise ValueError(f"Store path escapes repository root: {store_path!r}") from exc
    return candidate


def _atomic_write_jsonl(path: Path, rows: Sequence[dict[str, Any]]) -> None:
    """Atomically write JSONL rows via temp file + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".reopen_radar_",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


_PLACEHOLDER_BLOCKERS: frozenset[str] = frozenset(
    {"...", "..", ".", "todo", "tbd", "placeholder", "<blocker>"}
)
_DOCSTRING_TODO_RE = re.compile(
    r'"""[^"]*TODO\(\s*blocked[-_\s]?by\s*:',
    re.IGNORECASE,
)


def _is_garbage_hypothesis(hyp: RadarHypothesis) -> bool:
    """Return True if a hypothesis is a self-scraped or placeholder garbage record."""
    meta = hyp.metadata if isinstance(hyp.metadata, dict) else {}
    src_path = str(meta.get("source_path") or "").replace("\\", "/").strip().lower()
    if src_path.startswith("tests/") or src_path.startswith("fractalpus/pilots/reopen_ideas/"):
        return True

    source_kind = str(meta.get("source_kind") or "").strip().lower()
    if "blocker" in meta and isinstance(meta["blocker"], str):
        stripped = meta["blocker"].strip()
        if stripped:
            if (
                stripped.lower() in _PLACEHOLDER_BLOCKERS
                or not any(ch.isalnum() for ch in stripped)
            ):
                return True
        elif source_kind == "todo_blocked":
            return True

    if hyp.conditions and all(c.metric_key == "metric" for c in hyp.conditions):
        return True

    if source_kind == "todo_blocked" and _DOCSTRING_TODO_RE.search(hyp.description or ""):
        return True

    return False


def _shared_families_if_available(tags: Sequence[str]) -> list[str]:
    """Optionally enrich tags using epistemic reopen_triggers families."""
    try:
        from fractalpus.epistemic.reopen_triggers import canonical_abstraction_families

        return sorted(canonical_abstraction_families(tags))
    except Exception:
        return sorted({str(t).strip().lower() for t in tags if str(t).strip()})


class ReopenRadarRegistry:
    """Persistent, atomic JSONL registry of dormant/reopened hypotheses."""

    def __init__(
        self,
        store_path: Path | str | None = None,
        *,
        repo_root: Path | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
        self.store_path = _resolve_store_path(store_path, self.repo_root)
        self._hypotheses: dict[str, RadarHypothesis] = {}
        self._receipts: list[TriggerReceipt] = []
        self._alerts: list[WavePlanningAlert] = []
        self.quarantined_lines: int = 0
        self.sanitized_count: int = 0
        self._load()

    def _load(self) -> None:
        self._hypotheses.clear()
        self._receipts.clear()
        self._alerts.clear()
        self.quarantined_lines = 0
        self.sanitized_count = 0
        if not self.store_path.is_file():
            return
        try:
            text = self.store_path.read_text(encoding="utf-8-sig")
        except OSError:
            return

        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                raw = json.loads(stripped)
            except json.JSONDecodeError:
                self.quarantined_lines += 1
                continue
            if not isinstance(raw, dict):
                self.quarantined_lines += 1
                continue

            event = raw.get("event")
            record = raw.get("record")
            try:
                if event == "hypothesis" and isinstance(record, dict):
                    hyp = RadarHypothesis.from_dict(record)
                    self._hypotheses[hyp.hypothesis_id] = hyp
                elif event == "receipt" and isinstance(record, dict):
                    self._receipts.append(TriggerReceipt.from_dict(record))
                elif event == "alert" and isinstance(record, dict):
                    self._alerts.append(WavePlanningAlert.from_dict(record))
                elif "hypothesis_id" in raw or "decision_id" in raw:
                    hyp = RadarHypothesis.from_dict(raw)
                    self._hypotheses[hyp.hypothesis_id] = hyp
                else:
                    self.quarantined_lines += 1
            except (KeyError, TypeError, ValueError):
                self.quarantined_lines += 1

        self.sanitized_count = self.sanitize_garbage_records()

    def sanitize_garbage_records(self) -> int:
        """Drop self-scraped or placeholder garbage hypotheses in-memory (idempotent)."""
        garbage_ids = [
            hid for hid, hyp in self._hypotheses.items() if _is_garbage_hypothesis(hyp)
        ]
        for hid in garbage_ids:
            del self._hypotheses[hid]
        return len(garbage_ids)

    def sanitize(self) -> int:
        """Sanitize garbage records and persist to disk if any were removed."""
        dropped = self.sanitize_garbage_records()
        self.sanitized_count += dropped
        if dropped > 0:
            self._save()
        return dropped

    def _save(self) -> None:
        rows: list[dict[str, Any]] = []
        for hid in sorted(self._hypotheses):
            rows.append({"event": "hypothesis", "record": self._hypotheses[hid].to_dict()})
        for receipt in self._receipts:
            rows.append({"event": "receipt", "record": receipt.to_dict()})
        for alert in self._alerts:
            rows.append({"event": "alert", "record": alert.to_dict()})
        _atomic_write_jsonl(self.store_path, rows)

    def register(
        self,
        hypothesis: RadarHypothesis | None = None,
        *,
        hypothesis_id: str | None = None,
        title: str | None = None,
        description: str = "",
        conditions: Sequence[TriggerCondition | dict[str, Any]] = (),
        match_mode: str = "all",
        tags: Sequence[str] = (),
        affected_globs: Sequence[str] = (),
        reason_deferred: str = "",
        proposed_wave_action: str = "",
        expiry_utc: str | None = None,
        metadata: dict[str, Any] | None = None,
        status: str = "dormant",
        now_utc: str | None = None,
    ) -> RadarHypothesis:
        """Register or replace a hypothesis atomically in the store."""
        now = now_utc or utc_now_iso()
        if hypothesis is None:
            if not hypothesis_id:
                raise ValueError("Either hypothesis or hypothesis_id is required.")
            cond_objs = tuple(
                c if isinstance(c, TriggerCondition) else TriggerCondition.from_dict(c)
                for c in conditions
            )
            hypothesis = RadarHypothesis(
                hypothesis_id=hypothesis_id,
                title=title or hypothesis_id,
                description=description,
                status=status,
                conditions=cond_objs,
                match_mode=match_mode,
                tags=tuple(str(t) for t in tags),
                affected_globs=tuple(str(g) for g in affected_globs),
                reason_deferred=reason_deferred,
                proposed_wave_action=proposed_wave_action,
                created_at_utc=now,
                updated_at_utc=now,
                expiry_utc=expiry_utc,
                metadata=dict(metadata or {}),
            )
        self._hypotheses[hypothesis.hypothesis_id] = hypothesis
        self._save()
        return hypothesis

    def get(self, hypothesis_id: str) -> RadarHypothesis | None:
        return self._hypotheses.get(str(hypothesis_id).strip())

    def list_all(self, status: str | None = None) -> list[RadarHypothesis]:
        items = [self._hypotheses[k] for k in sorted(self._hypotheses)]
        if status is not None:
            if status not in VALID_STATUSES:
                raise ValueError(
                    f"Invalid status filter {status!r}; expected one of {sorted(VALID_STATUSES)}."
                )
            return [h for h in items if h.status == status]
        return items

    def list_dormant(self) -> list[RadarHypothesis]:
        return self.list_all(status="dormant")

    def list_reopened(self) -> list[RadarHypothesis]:
        return self.list_all(status="reopened_for_trial")

    def list_open(self) -> list[RadarHypothesis]:
        """Alias for compatibility with ReopenTriggerRegistry."""
        return self.list_dormant()

    def list_receipts(self) -> list[TriggerReceipt]:
        return list(self._receipts)

    def list_alerts(self) -> list[WavePlanningAlert]:
        return list(self._alerts)

    def list_evaluations(self) -> list[TriggerReceipt]:
        """Alias for compatibility with ReopenTriggerRegistry."""
        return self.list_receipts()

    def list_challenges(self) -> list[dict[str, Any]]:
        """Build structured wave-planning challenge objects for reopened hypotheses."""
        out: list[dict[str, Any]] = []
        alerts_by_hyp: dict[str, WavePlanningAlert] = {
            a.hypothesis_id: a for a in self._alerts
        }
        for hyp in self.list_reopened():
            alert = alerts_by_hyp.get(hyp.hypothesis_id)
            out.append(
                {
                    "challenge_id": f"chal-{hyp.hypothesis_id}",
                    "hypothesis_id": hyp.hypothesis_id,
                    "decision_id": hyp.hypothesis_id,
                    "title": hyp.title,
                    "status": hyp.status,
                    "severity": alert.severity if alert else "opportunity",
                    "recommended_action": (
                        (alert.recommended_action if alert else "")
                        or hyp.proposed_wave_action
                        or f"Schedule scoped trial for {hyp.hypothesis_id}"
                    ),
                    "affected_globs": list(hyp.affected_globs),
                    "abstraction_families": _shared_families_if_available(hyp.tags),
                    "receipt_id": hyp.last_receipt_id,
                    "reopened_at_utc": hyp.reopened_at_utc,
                    "matched_conditions": list(alert.matched_conditions) if alert else [],
                }
            )
        return out

    def reopen(
        self,
        hypothesis_id: str,
        *,
        reason: str = "",
        evidence: dict[str, Any] | None = None,
        source_paths: Sequence[str] = ("manual_reopen",),
        now_utc: str | None = None,
    ) -> tuple[RadarHypothesis, TriggerReceipt]:
        """Explicitly transition a hypothesis to ``reopened_for_trial`` with a receipt."""
        now = now_utc or utc_now_iso()
        hyp = self.get(hypothesis_id)
        if hyp is None:
            raise KeyError(f"Hypothesis not found: {hypothesis_id!r}")
        previous = hyp.status
        rid = make_receipt_id(hyp.hypothesis_id, now, salt=f"manual|{previous}")
        matched = [
            {
                "metric_key": "manual_reopen",
                "operator": "==",
                "threshold": True,
                "actual": True,
                "reason": reason or "explicitly reopened for trial",
            }
        ]
        receipt = TriggerReceipt(
            receipt_id=rid,
            hypothesis_id=hyp.hypothesis_id,
            evaluated_at_utc=now,
            matched_conditions=tuple(matched),
            telemetry_snapshot=dict(evidence or {}),
            source_paths=tuple(str(p) for p in source_paths),
            previous_status=previous,
            new_status="reopened_for_trial",
            summary=reason or f"Manually reopened {hyp.hypothesis_id} for trial.",
        )
        alert = WavePlanningAlert(
            alert_id=f"alert-{rid}",
            hypothesis_id=hyp.hypothesis_id,
            title=hyp.title,
            severity="opportunity",
            recommended_action=hyp.proposed_wave_action
            or f"Schedule scoped trial for {hyp.hypothesis_id}",
            matched_conditions=tuple(matched),
            receipt_id=rid,
            created_at_utc=now,
        )
        hyp.status = "reopened_for_trial"
        hyp.updated_at_utc = now
        hyp.reopened_at_utc = now
        hyp.last_receipt_id = rid
        hyp.last_evaluation = {
            "evaluated_at_utc": now,
            "matched": True,
            "receipt_id": rid,
            "reason": reason,
        }
        self._receipts.append(receipt)
        self._alerts.append(alert)
        self._save()
        return hyp, receipt

    def evaluate(
        self,
        *,
        metrics: dict[str, Any] | None = None,
        repo_root: Path | None = None,
        dry_run: bool = False,
        now_utc: str | None = None,
    ) -> EvaluationReport:
        """Autonomously evaluate dormant hypotheses against live repo telemetry.

        Crossed thresholds transition ``dormant -> reopened_for_trial`` with
        verifiable :class:`TriggerReceipt` and :class:`WavePlanningAlert` entries.
        """
        now = now_utc or utc_now_iso()
        root = Path(repo_root).resolve() if repo_root is not None else self.repo_root
        snapshot, sources = collect_telemetry_snapshot(root, overrides=metrics)

        dormant = self.list_dormant()
        new_receipts: list[TriggerReceipt] = []
        new_alerts: list[WavePlanningAlert] = []
        reopened_ids: list[str] = []
        mutated = False

        for hyp in dormant:
            if not hyp.conditions:
                continue
            results: list[dict[str, Any]] = []
            matched_results: list[dict[str, Any]] = []
            for cond in hyp.conditions:
                matched, actual = cond.evaluate(snapshot)
                entry = {
                    "metric_key": cond.metric_key,
                    "operator": cond.operator,
                    "threshold": cond.threshold,
                    "unit": cond.unit,
                    "actual": actual,
                    "matched": matched,
                }
                results.append(entry)
                if matched:
                    matched_results.append(entry)

            triggered = (
                len(matched_results) == len(hyp.conditions)
                if hyp.match_mode == "all"
                else len(matched_results) > 0
            )
            if not triggered:
                if not dry_run:
                    hyp.last_evaluation = {
                        "evaluated_at_utc": now,
                        "matched": False,
                        "conditions_checked": len(results),
                        "conditions_matched": len(matched_results),
                        "results": results,
                    }
                    hyp.updated_at_utc = now
                    mutated = True
                continue

            rid = make_receipt_id(
                hyp.hypothesis_id,
                now,
                salt=json.dumps(matched_results, sort_keys=True),
            )
            relevant_snapshot = {
                c.metric_key: snapshot[c.metric_key]
                for c in hyp.conditions
                if c.metric_key in snapshot
            }
            summary = (
                f"Autonomic trigger fired for {hyp.hypothesis_id} "
                f"({len(matched_results)}/{len(hyp.conditions)} conditions matched)."
            )
            receipt = TriggerReceipt(
                receipt_id=rid,
                hypothesis_id=hyp.hypothesis_id,
                evaluated_at_utc=now,
                matched_conditions=tuple(matched_results),
                telemetry_snapshot=relevant_snapshot,
                source_paths=sources,
                previous_status="dormant",
                new_status="reopened_for_trial",
                summary=summary,
            )
            alert = WavePlanningAlert(
                alert_id=f"alert-{rid}",
                hypothesis_id=hyp.hypothesis_id,
                title=hyp.title,
                severity="high" if len(matched_results) == len(hyp.conditions) else "opportunity",
                recommended_action=hyp.proposed_wave_action
                or f"Reopen {hyp.hypothesis_id} for bounded trial wave.",
                matched_conditions=tuple(matched_results),
                receipt_id=rid,
                created_at_utc=now,
            )
            reopened_ids.append(hyp.hypothesis_id)
            new_receipts.append(receipt)
            new_alerts.append(alert)

            if not dry_run:
                hyp.status = "reopened_for_trial"
                hyp.updated_at_utc = now
                hyp.reopened_at_utc = now
                hyp.last_receipt_id = rid
                hyp.last_evaluation = {
                    "evaluated_at_utc": now,
                    "matched": True,
                    "receipt_id": rid,
                    "results": results,
                }
                self._receipts.append(receipt)
                self._alerts.append(alert)
                mutated = True

        if mutated and not dry_run:
            self._save()

        return EvaluationReport(
            evaluated_at_utc=now,
            store_path=str(self.store_path),
            total_hypotheses=len(self._hypotheses),
            dormant_checked=len(dormant),
            reopened_count=len(reopened_ids),
            reopened_ids=tuple(reopened_ids),
            receipts=tuple(new_receipts),
            alerts=tuple(new_alerts),
            telemetry_keys=tuple(sorted(snapshot)),
            telemetry_sources=sources,
            dry_run=dry_run,
        )

    def status_summary(self) -> dict[str, Any]:
        all_items = self.list_all()
        dormant = [h for h in all_items if h.status == "dormant"]
        reopened = [h for h in all_items if h.status == "reopened_for_trial"]
        return {
            "status": "ok" if self.store_path.is_file() else "empty_store",
            "store_path": str(self.store_path),
            "total_count": len(all_items),
            "dormant_count": len(dormant),
            "reopened_count": len(reopened),
            "open_count": len(dormant),
            "challenge_count": len(reopened),
            "evaluation_count": len(self._receipts),
            "alert_count": len(self._alerts),
            "quarantined_lines": self.quarantined_lines,
            "sanitized_count": self.sanitized_count,
            "open_decision_ids": [h.hypothesis_id for h in dormant[:20]],
            "reopened_ids": [h.hypothesis_id for h in reopened[:20]],
        }


__all__ = ["ReopenRadarRegistry"]
