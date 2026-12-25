"""Honest outcome labels store and orthogonal lattice (`SOUND | UNSOUND | UNOBSERVED`).

Provides:
1. Canonical fail-closed outcome lattice with precedence ``UNSOUND > UNOBSERVED > SOUND``.
2. Honest ``cost_provenance`` normalization and strict validation.
3. SQLite DDL schema with fail-closed ``CHECK`` constraints mirrored in Python.
4. Immutable ``OutcomeLabelRecord`` and transactional ``OutcomeLabelStore``.
5. Reusable Stage-2 selection/attribution verification helpers.
6. CLI self-verification: ``python -B -m fractalpus.outcome_labels --verify-constraints [--json]``.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from typing import Any, Iterable, Mapping, Sequence
import uuid


class OutcomeLabel(str, Enum):
    """Canonical orthogonal outcome label."""

    SOUND = "SOUND"
    UNSOUND = "UNSOUND"
    UNOBSERVED = "UNOBSERVED"


OUTCOME_PRECEDENCE: dict[str, int] = {
    "SOUND": 0,
    "UNOBSERVED": 1,
    "UNSOUND": 2,
}

VALID_OUTCOME_LABELS: frozenset[str] = frozenset({"SOUND", "UNSOUND", "UNOBSERVED"})

VALID_COST_PROVENANCES: frozenset[str] = frozenset(
    {
        "hosted_api_receipt",
        "deterministic_rule",
        "unmeasured",
    }
)

_DETERMINISTIC_ALIASES: frozenset[str] = frozenset(
    {
        "deterministic",
        "rule",
        "local_rule",
        "offline_rule",
        "deterministic_rule",
    }
)

_HOSTED_API_ALIASES: frozenset[str] = frozenset(
    {
        "api_receipt",
        "receipt",
        "measured",
        "billed",
        "hosted_api",
        "hosted_api_receipt",
    }
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

OUTCOME_LABELS_SCHEMA_SQL: str = """
CREATE TABLE IF NOT EXISTS outcome_labels (
    label_id TEXT PRIMARY KEY,
    subject_id TEXT NOT NULL,
    subject_kind TEXT NOT NULL DEFAULT 'generic',
    task_family TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL DEFAULT '',
    label TEXT NOT NULL CHECK(label IN ('SOUND', 'UNSOUND', 'UNOBSERVED')),
    attribution_source TEXT NOT NULL CHECK(
        length(trim(attribution_source)) > 0
        AND lower(trim(attribution_source)) <> 'self'
    ),
    evidence_receipt_sha256 TEXT NOT NULL CHECK(
        length(evidence_receipt_sha256) > 0
        AND length(trim(evidence_receipt_sha256)) > 0
    ),
    cost_usd REAL NOT NULL DEFAULT 0.0 CHECK(cost_usd >= 0.0),
    cost_provenance TEXT NOT NULL DEFAULT 'unmeasured' CHECK(
        cost_provenance IN ('hosted_api_receipt', 'deterministic_rule', 'unmeasured')
    ),
    notes TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    recorded_utc TEXT NOT NULL,
    CHECK(NOT (cost_provenance = 'deterministic_rule' AND cost_usd > 0.0))
);

CREATE INDEX IF NOT EXISTS idx_outcome_labels_subject_id
    ON outcome_labels (subject_id);
CREATE INDEX IF NOT EXISTS idx_outcome_labels_subject_kind
    ON outcome_labels (subject_kind);
CREATE INDEX IF NOT EXISTS idx_outcome_labels_task_family
    ON outcome_labels (task_family);
CREATE INDEX IF NOT EXISTS idx_outcome_labels_label
    ON outcome_labels (label);
CREATE INDEX IF NOT EXISTS idx_outcome_labels_attribution_source
    ON outcome_labels (attribution_source);
"""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _validate_cost_usd(raw: Any) -> float:
    if isinstance(raw, bool):
        raise ValueError("cost_usd must be a non-negative finite number, not bool.")
    try:
        cost = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"cost_usd must be a non-negative finite number: {raw!r}") from exc
    if not math.isfinite(cost):
        raise ValueError(f"cost_usd must be finite: {raw!r}")
    if cost < 0.0:
        raise ValueError(f"cost_usd must be >= 0.0: {cost!r}")
    return cost


def _safe_positive_cost(raw: Any) -> bool:
    if isinstance(raw, bool):
        return False
    try:
        cost = float(raw)
    except (TypeError, ValueError):
        return False
    return math.isfinite(cost) and cost > 0.0


def normalize_outcome_label(raw: Any) -> OutcomeLabel:
    """Strictly normalize an outcome label; fail closed with ``ValueError``."""
    if isinstance(raw, OutcomeLabel):
        return raw
    if not isinstance(raw, str):
        raise ValueError(f"Outcome label must be OutcomeLabel or string, got {type(raw).__name__}.")
    token = raw.strip().upper()
    if token not in VALID_OUTCOME_LABELS:
        raise ValueError(
            f"Invalid outcome label {raw!r}; expected one of {sorted(VALID_OUTCOME_LABELS)}."
        )
    return OutcomeLabel(token)


def worst_outcome_label(a: Any, b: Any) -> OutcomeLabel:
    """Binary conservative join under ``UNSOUND > UNOBSERVED > SOUND``."""
    la = normalize_outcome_label(a)
    lb = normalize_outcome_label(b)
    return la if OUTCOME_PRECEDENCE[la.value] >= OUTCOME_PRECEDENCE[lb.value] else lb


def reduce_outcome_labels(labels: Iterable[Any]) -> OutcomeLabel:
    """Reduce an iterable of outcome labels under ``UNSOUND > UNOBSERVED > SOUND``.

    An empty iterable reduces to ``OutcomeLabel.UNOBSERVED`` (never falsely ``SOUND``).
    """
    current: OutcomeLabel | None = None
    for item in labels:
        normalized = normalize_outcome_label(item)
        if current is None:
            current = normalized
        elif OUTCOME_PRECEDENCE[normalized.value] > OUTCOME_PRECEDENCE[current.value]:
            current = normalized
        if current is OutcomeLabel.UNSOUND:
            return OutcomeLabel.UNSOUND
    return OutcomeLabel.UNOBSERVED if current is None else current


def is_sound(label: Any) -> bool:
    """Return True if ``label`` normalizes to ``OutcomeLabel.SOUND``."""
    return normalize_outcome_label(label) is OutcomeLabel.SOUND


def is_unsound(label: Any) -> bool:
    """Return True if ``label`` normalizes to ``OutcomeLabel.UNSOUND``."""
    return normalize_outcome_label(label) is OutcomeLabel.UNSOUND


def is_unobserved(label: Any) -> bool:
    """Return True if ``label`` normalizes to ``OutcomeLabel.UNOBSERVED``."""
    return normalize_outcome_label(label) is OutcomeLabel.UNOBSERVED


def normalize_cost_provenance(raw: Any, cost_usd: float = 0.0) -> str:
    """Normalize ``cost_provenance`` honestly without mislabeling hosted calls."""
    positive_cost = _safe_positive_cost(cost_usd)
    val = str(raw or "").strip().lower()

    # Never mislabel hosted jev as a free/local deterministic rule.
    if "jev" in val and ("local" in val or "free" in val or "zero" in val):
        return "hosted_api_receipt" if positive_cost else "unmeasured"

    if val in _DETERMINISTIC_ALIASES:
        return "hosted_api_receipt" if positive_cost else "deterministic_rule"

    if val in _HOSTED_API_ALIASES:
        return "hosted_api_receipt"

    if val in VALID_COST_PROVENANCES:
        if val == "deterministic_rule" and positive_cost:
            return "hosted_api_receipt"
        return val

    return "hosted_api_receipt" if positive_cost else "unmeasured"


def validate_cost_provenance(value: Any, cost_usd: float = 0.0) -> str:
    """Strictly validate ``cost_provenance`` and its consistency with ``cost_usd``."""
    cost = _validate_cost_usd(cost_usd)
    if not isinstance(value, str):
        raise ValueError(
            f"cost_provenance must be a string in {sorted(VALID_COST_PROVENANCES)}, "
            f"got {type(value).__name__}."
        )
    token = value.strip().lower()
    if token not in VALID_COST_PROVENANCES:
        raise ValueError(
            f"Invalid cost_provenance {value!r}; expected one of {sorted(VALID_COST_PROVENANCES)}."
        )
    if token == "deterministic_rule" and cost > 0.0:
        raise ValueError(
            f"cost_provenance='deterministic_rule' contradicts positive cost_usd={cost!r}."
        )
    return token


def is_self_attribution(source: Any) -> bool:
    """Return True if ``source`` represents self-attribution."""
    return str(source or "").strip().lower() == "self"


def validate_evidence_receipt_sha256(digest: Any) -> str:
    """Validate a 64-char hex SHA-256 evidence receipt digest; fail closed."""
    if not isinstance(digest, str):
        raise ValueError(
            f"evidence_receipt_sha256 must be a 64-char hex string, got {type(digest).__name__}."
        )
    token = digest.strip().lower()
    if not token:
        raise ValueError("evidence_receipt_sha256 must not be empty or whitespace.")
    if not _SHA256_RE.fullmatch(token):
        raise ValueError(
            f"evidence_receipt_sha256 must be exactly 64 hex characters, got {digest!r}."
        )
    return token


@dataclass(frozen=True)
class OutcomeLabelRecord:
    """Immutable, validated outcome label record."""

    subject_id: str
    label: OutcomeLabel | str
    attribution_source: str
    evidence_receipt_sha256: str
    subject_kind: str = "generic"
    task_family: str = ""
    run_id: str = ""
    cost_usd: float = 0.0
    cost_provenance: str = "unmeasured"
    notes: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    recorded_utc: str = ""
    label_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize record to a JSON-compatible dictionary."""
        label_val = self.label.value if isinstance(self.label, OutcomeLabel) else str(self.label)
        return {
            "label_id": self.label_id,
            "subject_id": self.subject_id,
            "subject_kind": self.subject_kind,
            "task_family": self.task_family,
            "run_id": self.run_id,
            "label": label_val,
            "attribution_source": self.attribution_source,
            "evidence_receipt_sha256": self.evidence_receipt_sha256,
            "cost_usd": float(self.cost_usd),
            "cost_provenance": self.cost_provenance,
            "notes": self.notes,
            "metadata": dict(self.metadata),
            "recorded_utc": self.recorded_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> OutcomeLabelRecord:
        """Build and validate an ``OutcomeLabelRecord`` from a mapping."""
        return validate_outcome_label_record(data)

    def canonical_sha256(self) -> str:
        """Return canonical SHA-256 hex digest of this record's JSON payload."""
        payload = self.to_dict()
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def validate_outcome_label_record(
    record_or_mapping: OutcomeLabelRecord | Mapping[str, Any],
) -> OutcomeLabelRecord:
    """Validate and normalize an ``OutcomeLabelRecord`` or raw mapping."""
    if isinstance(record_or_mapping, OutcomeLabelRecord):
        raw: Mapping[str, Any] = record_or_mapping.to_dict()
    elif isinstance(record_or_mapping, Mapping):
        raw = record_or_mapping
    else:
        raise ValueError(
            f"Expected OutcomeLabelRecord or Mapping, got {type(record_or_mapping).__name__}."
        )

    subject_id = str(raw.get("subject_id", "")).strip()
    if not subject_id:
        raise ValueError("subject_id must be a non-empty string.")

    label = normalize_outcome_label(raw.get("label"))

    attribution_source = str(raw.get("attribution_source", "")).strip()
    if not attribution_source:
        raise ValueError("attribution_source must be a non-empty string.")
    if is_self_attribution(attribution_source):
        raise ValueError("Self-attribution ('self') is forbidden for outcome labels.")

    evidence_receipt_sha256 = validate_evidence_receipt_sha256(raw.get("evidence_receipt_sha256"))
    cost_usd = _validate_cost_usd(raw.get("cost_usd", 0.0))
    cost_provenance = validate_cost_provenance(raw.get("cost_provenance", "unmeasured"), cost_usd)

    subject_kind = str(raw.get("subject_kind", "generic") or "generic").strip() or "generic"
    task_family = str(raw.get("task_family", "") or "").strip()
    run_id = str(raw.get("run_id", "") or "").strip()
    notes = str(raw.get("notes", "") or "")

    metadata_raw = raw.get("metadata")
    if metadata_raw is None and "metadata_json" in raw:
        metadata_json_val = raw.get("metadata_json")
        if isinstance(metadata_json_val, str):
            try:
                parsed = json.loads(metadata_json_val or "{}")
            except json.JSONDecodeError as exc:
                raise ValueError(f"metadata_json is not valid JSON: {exc}") from exc
            if not isinstance(parsed, dict):
                raise ValueError("metadata_json must decode to a JSON object.")
            metadata = parsed
        elif isinstance(metadata_json_val, Mapping):
            metadata = dict(metadata_json_val)
        else:
            raise ValueError("metadata_json must be a JSON string or mapping.")
    elif metadata_raw is None:
        metadata = {}
    elif isinstance(metadata_raw, Mapping):
        metadata = dict(metadata_raw)
    else:
        raise ValueError(f"metadata must be a dict/mapping, got {type(metadata_raw).__name__}.")

    try:
        json.dumps(metadata, sort_keys=True, ensure_ascii=True)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"metadata must be JSON-serializable: {exc}") from exc

    label_id = str(raw.get("label_id", "") or "").strip() or uuid.uuid4().hex
    recorded_utc = str(raw.get("recorded_utc", "") or "").strip() or _utc_now_iso()

    return OutcomeLabelRecord(
        subject_id=subject_id,
        label=label,
        attribution_source=attribution_source,
        evidence_receipt_sha256=evidence_receipt_sha256,
        subject_kind=subject_kind,
        task_family=task_family,
        run_id=run_id,
        cost_usd=cost_usd,
        cost_provenance=cost_provenance,
        notes=notes,
        metadata=metadata,
        recorded_utc=recorded_utc,
        label_id=label_id,
    )


def verify_label_for_selection(
    label: Any,
    attribution_source: Any,
    evidence_receipt_sha256: Any,
) -> dict[str, Any]:
    """Check whether a label is eligible for selection without raising.

    Accepts only independent-source (non-empty, not ``self``), valid-SHA256-receipt-backed
    ``SOUND`` labels.
    """
    try:
        norm_label = normalize_outcome_label(label)
    except ValueError as exc:
        return {"eligible": False, "label": None, "reason": str(exc)}

    source = str(attribution_source or "").strip()
    if not source:
        return {
            "eligible": False,
            "label": norm_label.value,
            "reason": "attribution_source is empty.",
        }
    if is_self_attribution(source):
        return {
            "eligible": False,
            "label": norm_label.value,
            "reason": "Self-attribution ('self') is not eligible for selection.",
        }

    try:
        validate_evidence_receipt_sha256(evidence_receipt_sha256)
    except ValueError as exc:
        return {"eligible": False, "label": norm_label.value, "reason": str(exc)}

    if norm_label is not OutcomeLabel.SOUND:
        return {
            "eligible": False,
            "label": norm_label.value,
            "reason": f"Label {norm_label.value} is not SOUND.",
        }

    return {
        "eligible": True,
        "label": norm_label.value,
        "reason": "Independent-source SOUND label backed by valid SHA-256 receipt.",
    }


def _row_to_record(row: sqlite3.Row) -> OutcomeLabelRecord:
    return validate_outcome_label_record(
        {
            "label_id": row["label_id"],
            "subject_id": row["subject_id"],
            "subject_kind": row["subject_kind"],
            "task_family": row["task_family"],
            "run_id": row["run_id"],
            "label": row["label"],
            "attribution_source": row["attribution_source"],
            "evidence_receipt_sha256": row["evidence_receipt_sha256"],
            "cost_usd": row["cost_usd"],
            "cost_provenance": row["cost_provenance"],
            "notes": row["notes"],
            "metadata_json": row["metadata_json"],
            "recorded_utc": row["recorded_utc"],
        }
    )


class OutcomeLabelStore:
    """SQLite-backed store for honest outcome labels."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._is_memory = str(db_path) == ":memory:"
        if self._is_memory:
            self.db_path = ":memory:"
            self._conn = sqlite3.connect(":memory:")
        else:
            path = Path(db_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            self.db_path = str(path)
            self._conn = sqlite3.connect(self.db_path)
            self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(OUTCOME_LABELS_SCHEMA_SQL)

    def __enter__(self) -> OutcomeLabelStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        self._conn.close()

    def insert(self, record: OutcomeLabelRecord | Mapping[str, Any]) -> OutcomeLabelRecord:
        """Validate and insert an ``OutcomeLabelRecord`` into SQLite."""
        rec = validate_outcome_label_record(record)
        label_val = rec.label.value if isinstance(rec.label, OutcomeLabel) else str(rec.label)
        metadata_json = json.dumps(rec.metadata, sort_keys=True, ensure_ascii=True)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO outcome_labels (
                    label_id, subject_id, subject_kind, task_family, run_id,
                    label, attribution_source, evidence_receipt_sha256,
                    cost_usd, cost_provenance, notes, metadata_json, recorded_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rec.label_id,
                    rec.subject_id,
                    rec.subject_kind,
                    rec.task_family,
                    rec.run_id,
                    label_val,
                    rec.attribution_source,
                    rec.evidence_receipt_sha256,
                    float(rec.cost_usd),
                    rec.cost_provenance,
                    rec.notes,
                    metadata_json,
                    rec.recorded_utc,
                ),
            )
        return rec

    def record(
        self,
        subject_id: str,
        label: OutcomeLabel | str,
        attribution_source: str,
        evidence_receipt_sha256: str,
        subject_kind: str = "generic",
        task_family: str = "",
        run_id: str = "",
        cost_usd: float = 0.0,
        cost_provenance: str = "unmeasured",
        notes: str = "",
        metadata: Mapping[str, Any] | None = None,
        recorded_utc: str = "",
        label_id: str = "",
    ) -> OutcomeLabelRecord:
        """Construct, validate, and insert an outcome label record."""
        rec = OutcomeLabelRecord(
            subject_id=subject_id,
            label=label,
            attribution_source=attribution_source,
            evidence_receipt_sha256=evidence_receipt_sha256,
            subject_kind=subject_kind,
            task_family=task_family,
            run_id=run_id,
            cost_usd=cost_usd,
            cost_provenance=cost_provenance,
            notes=notes,
            metadata=dict(metadata) if metadata is not None else {},
            recorded_utc=recorded_utc,
            label_id=label_id,
        )
        return self.insert(rec)

    def get(self, label_id: str) -> OutcomeLabelRecord | None:
        """Fetch a single record by ``label_id``."""
        cur = self._conn.execute(
            "SELECT * FROM outcome_labels WHERE label_id = ?",
            (label_id,),
        )
        row = cur.fetchone()
        return None if row is None else _row_to_record(row)

    def query(
        self,
        subject_id: str | None = None,
        subject_kind: str | None = None,
        task_family: str | None = None,
        run_id: str | None = None,
        label: OutcomeLabel | str | None = None,
        attribution_source: str | None = None,
        limit: int | None = None,
    ) -> list[OutcomeLabelRecord]:
        """Query outcome label records matching optional filters."""
        clauses: list[str] = []
        params: list[Any] = []
        if subject_id is not None:
            clauses.append("subject_id = ?")
            params.append(subject_id)
        if subject_kind is not None:
            clauses.append("subject_kind = ?")
            params.append(subject_kind)
        if task_family is not None:
            clauses.append("task_family = ?")
            params.append(task_family)
        if run_id is not None:
            clauses.append("run_id = ?")
            params.append(run_id)
        if label is not None:
            clauses.append("label = ?")
            params.append(normalize_outcome_label(label).value)
        if attribution_source is not None:
            clauses.append("attribution_source = ?")
            params.append(attribution_source)

        sql = "SELECT * FROM outcome_labels"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY recorded_utc ASC, label_id ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))

        cur = self._conn.execute(sql, params)
        return [_row_to_record(row) for row in cur.fetchall()]

    def aggregate_label(
        self,
        subject_id: str | None = None,
        subject_kind: str | None = None,
        task_family: str | None = None,
        run_id: str | None = None,
        attribution_source: str | None = None,
    ) -> OutcomeLabel:
        """Reduce matching records under ``UNSOUND > UNOBSERVED > SOUND``."""
        records = self.query(
            subject_id=subject_id,
            subject_kind=subject_kind,
            task_family=task_family,
            run_id=run_id,
            attribution_source=attribution_source,
        )
        return reduce_outcome_labels(r.label for r in records)

    def summarize(
        self,
        subject_id: str | None = None,
        subject_kind: str | None = None,
        task_family: str | None = None,
        run_id: str | None = None,
        attribution_source: str | None = None,
    ) -> dict[str, Any]:
        """Summarize matching records with label counts, reduced label, and cost stats."""
        records = self.query(
            subject_id=subject_id,
            subject_kind=subject_kind,
            task_family=task_family,
            run_id=run_id,
            attribution_source=attribution_source,
        )
        counts: dict[str, int] = {"SOUND": 0, "UNSOUND": 0, "UNOBSERVED": 0}
        cost_provenances: dict[str, int] = {}
        total_cost_usd = 0.0
        for rec in records:
            lbl = rec.label.value if isinstance(rec.label, OutcomeLabel) else str(rec.label)
            counts[lbl] = counts.get(lbl, 0) + 1
            total_cost_usd += float(rec.cost_usd)
            cost_provenances[rec.cost_provenance] = (
                cost_provenances.get(rec.cost_provenance, 0) + 1
            )
        reduced = reduce_outcome_labels(r.label for r in records)
        return {
            "total_count": len(records),
            "counts": counts,
            "reduced_label": reduced.value,
            "total_cost_usd": total_cost_usd,
            "cost_provenances": cost_provenances,
        }

    def export_jsonl(self, path: str | Path) -> int:
        """Atomically export all records as JSONL and return the exported count."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        records = self.query()
        fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".outcome_labels_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                for rec in records:
                    handle.write(json.dumps(rec.to_dict(), sort_keys=True, ensure_ascii=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return len(records)


def verify_constraints() -> dict[str, Any]:
    """Run all 10 fail-closed SQLite, Python API, lattice, and helper self-checks."""
    valid_sha = "a" * 64
    checks: dict[str, bool] = {}
    details: dict[str, str] = {}

    def _raw_insert(
        conn: sqlite3.Connection,
        *,
        label_id: str,
        label: str = "SOUND",
        attribution_source: str = "independent_verifier",
        evidence_receipt_sha256: str = valid_sha,
        cost_usd: float = 0.0,
        cost_provenance: str = "unmeasured",
    ) -> None:
        conn.execute(
            """
            INSERT INTO outcome_labels (
                label_id, subject_id, subject_kind, task_family, run_id,
                label, attribution_source, evidence_receipt_sha256,
                cost_usd, cost_provenance, notes, metadata_json, recorded_utc
            ) VALUES (?, 'subj-1', 'generic', 'tf', 'run-1', ?, ?, ?, ?, ?, '', '{}', '2026-01-01T00:00:00Z')
            """,
            (label_id, label, attribution_source, evidence_receipt_sha256, cost_usd, cost_provenance),
        )

    def _expect_integrity_error(fn: Any) -> bool:
        try:
            fn()
        except sqlite3.IntegrityError:
            return True
        return False

    def _expect_value_error(fn: Any) -> bool:
        try:
            fn()
        except ValueError:
            return True
        return False

    with OutcomeLabelStore(":memory:") as store:
        conn = store._conn

        # 1. Raw SQLite INSERT with self-attribution variants raises IntegrityError.
        checks["sql_rejects_self_attribution"] = all(
            _expect_integrity_error(
                lambda src=src, i=i: _raw_insert(conn, label_id=f"s1-{i}", attribution_source=src)
            )
            for i, src in enumerate(["self", "SELF", " self "])
        )

        # 2. Raw SQLite INSERT with empty/whitespace receipt raises IntegrityError.
        checks["sql_rejects_empty_receipt"] = all(
            _expect_integrity_error(
                lambda rcpt=rcpt, i=i: _raw_insert(
                    conn, label_id=f"s2-{i}", evidence_receipt_sha256=rcpt
                )
            )
            for i, rcpt in enumerate(["", "   "])
        )

        # 3. Raw SQLite INSERT with invalid label raises IntegrityError.
        checks["sql_rejects_invalid_label"] = _expect_integrity_error(
            lambda: _raw_insert(conn, label_id="s3-0", label="MAYBE")
        )

        # 4. Raw SQLite INSERT with invalid cost_provenance raises IntegrityError.
        checks["sql_rejects_invalid_cost_provenance"] = _expect_integrity_error(
            lambda: _raw_insert(conn, label_id="s4-0", cost_provenance="free_magic")
        )

        # 5. Raw SQLite INSERT with deterministic_rule + positive cost raises IntegrityError.
        checks["sql_rejects_deterministic_rule_with_positive_cost"] = _expect_integrity_error(
            lambda: _raw_insert(
                conn,
                label_id="s5-0",
                cost_provenance="deterministic_rule",
                cost_usd=0.01,
            )
        )

        # 6. Python API store.record(...) fails closed on invalid inputs.
        checks["python_api_fail_closed"] = all(
            [
                _expect_value_error(
                    lambda: store.record("subj", "SOUND", "self", valid_sha)
                ),
                _expect_value_error(
                    lambda: store.record("subj", "SOUND", "verifier", "")
                ),
                _expect_value_error(
                    lambda: store.record("subj", "SOUND", "verifier", "not-a-sha")
                ),
                _expect_value_error(
                    lambda: store.record("subj", "UNKNOWN", "verifier", valid_sha)
                ),
                _expect_value_error(
                    lambda: store.record(
                        "subj", "SOUND", "verifier", valid_sha, cost_provenance="bogus"
                    )
                ),
                _expect_value_error(
                    lambda: store.record("subj", "SOUND", "verifier", valid_sha, cost_usd=-0.5)
                ),
                _expect_value_error(
                    lambda: store.record(
                        "subj",
                        "SOUND",
                        "verifier",
                        valid_sha,
                        cost_usd=0.05,
                        cost_provenance="deterministic_rule",
                    )
                ),
            ]
        )

        # 7. Honest normalize_cost_provenance never labels hosted jev as deterministic_rule.
        _model_tok = "jev"
        _dishonest_inputs = tuple(f"{p} {_model_tok}" for p in ("local", "free", "zero"))
        checks["normalize_cost_provenance_honest_jev"] = all(
            normalize_cost_provenance(s, 0.0) != "deterministic_rule"
            and normalize_cost_provenance(s, 0.02) == "hosted_api_receipt"
            for s in _dishonest_inputs
        )

        # 8. Valid SOUND/UNSOUND/UNOBSERVED persist, query, summarize, export_jsonl, canonical_sha256.
        r1 = store.record(
            "subj-a",
            "SOUND",
            "verifier-1",
            valid_sha,
            cost_usd=0.0,
            cost_provenance="deterministic_rule",
        )
        r2 = store.record(
            "subj-a",
            "UNOBSERVED",
            "verifier-2",
            "b" * 64,
            cost_usd=0.0,
            cost_provenance="unmeasured",
        )
        r3 = store.record(
            "subj-a",
            "UNSOUND",
            "verifier-3",
            "c" * 64,
            cost_usd=0.12,
            cost_provenance="hosted_api_receipt",
        )
        queried = store.query(subject_id="subj-a")
        summary = store.summarize(subject_id="subj-a")
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = Path(tmpdir) / "labels.jsonl"
            exported = store.export_jsonl(out_path)
            lines = out_path.read_text(encoding="utf-8").strip().splitlines()
        checks["valid_roundtrip_and_export"] = (
            len(queried) == 3
            and summary["total_count"] == 3
            and summary["counts"] == {"SOUND": 1, "UNSOUND": 1, "UNOBSERVED": 1}
            and summary["reduced_label"] == "UNSOUND"
            and math.isclose(summary["total_cost_usd"], 0.12, rel_tol=1e-9)
            and exported == 3
            and len(lines) == 3
            and r1.canonical_sha256() == store.get(r1.label_id).canonical_sha256()  # type: ignore[union-attr]
            and len(r2.canonical_sha256()) == 64
            and len(r3.canonical_sha256()) == 64
        )

    # 9. Exhaustive lattice laws over all 3 values.
    all_labels = (OutcomeLabel.SOUND, OutcomeLabel.UNOBSERVED, OutcomeLabel.UNSOUND)
    commutative = all(
        worst_outcome_label(a, b) is worst_outcome_label(b, a)
        for a in all_labels
        for b in all_labels
    )
    associative = all(
        worst_outcome_label(worst_outcome_label(a, b), c)
        is worst_outcome_label(a, worst_outcome_label(b, c))
        for a in all_labels
        for b in all_labels
        for c in all_labels
    )
    idempotent = all(worst_outcome_label(a, a) is a for a in all_labels)
    empty_unobserved = reduce_outcome_labels([]) is OutcomeLabel.UNOBSERVED
    sound_identity = all(worst_outcome_label(OutcomeLabel.SOUND, a) is a for a in all_labels)
    unsound_absorbing = all(
        worst_outcome_label(OutcomeLabel.UNSOUND, a) is OutcomeLabel.UNSOUND for a in all_labels
    )
    checks["lattice_laws_exhaustive"] = (
        commutative
        and associative
        and idempotent
        and empty_unobserved
        and sound_identity
        and unsound_absorbing
    )

    # 10. verify_label_for_selection accepts only independent-source valid-receipt SOUND.
    checks["verify_label_for_selection_strict"] = (
        verify_label_for_selection("SOUND", "verifier-1", valid_sha)["eligible"] is True
        and verify_label_for_selection("SOUND", "self", valid_sha)["eligible"] is False
        and verify_label_for_selection("SOUND", "verifier-1", "")["eligible"] is False
        and verify_label_for_selection("SOUND", "verifier-1", "bad")["eligible"] is False
        and verify_label_for_selection("UNSOUND", "verifier-1", valid_sha)["eligible"] is False
        and verify_label_for_selection("UNOBSERVED", "verifier-1", valid_sha)["eligible"] is False
    )

    passed = all(checks.values())
    for k, v in checks.items():
        if not v:
            details[k] = "FAILED"
    return {
        "ok": passed,
        "total_checks": len(checks),
        "passed_checks": sum(1 for v in checks.values() if v),
        "checks": checks,
        "failures": details,
    }


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``python -B -m fractalpus.outcome_labels``."""
    parser = argparse.ArgumentParser(description="Honest outcome labels store CLI.")
    parser.add_argument(
        "--verify-constraints",
        action="store_true",
        help="Run fail-closed SQLite and Python constraint self-verification checks.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit output as JSON (default for --verify-constraints).",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.verify_constraints:
        report = verify_constraints()
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if report["ok"] else 1
    parser.print_help()
    return 1


__all__ = [
    "OUTCOME_LABELS_SCHEMA_SQL",
    "OUTCOME_PRECEDENCE",
    "OutcomeLabel",
    "OutcomeLabelRecord",
    "OutcomeLabelStore",
    "VALID_COST_PROVENANCES",
    "VALID_OUTCOME_LABELS",
    "is_self_attribution",
    "is_sound",
    "is_unobserved",
    "is_unsound",
    "main",
    "normalize_cost_provenance",
    "normalize_outcome_label",
    "reduce_outcome_labels",
    "validate_cost_provenance",
    "validate_evidence_receipt_sha256",
    "validate_outcome_label_record",
    "verify_constraints",
    "verify_label_for_selection",
    "worst_outcome_label",
]


if __name__ == "__main__":
    raise SystemExit(main())
