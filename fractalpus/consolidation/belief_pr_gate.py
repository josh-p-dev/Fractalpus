"""Fail-Closed Pre-PR Zombie-Belief Hygiene Gate (#4068).

Inspects unified git diffs or diffed file contents across docs, rules, prompts,
skills, and hooks against a registry of expired, retracted, or superseded
beliefs. Blocks any PR diff that re-introduces a zombie belief and emits a
unified-diff ``remediation_diff`` for every violation.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fractalpus.consolidation.invariant_extractor import extract_concepts
from fractalpus.consolidation.semantic_fanout import expand_concepts

SCHEMA_VERSION = "ZombieGateReportV1"
VALID_ZOMBIE_STATUSES: frozenset[str] = frozenset({"expired", "retracted", "superseded"})

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass(frozen=True)
class ZombieBeliefRecord:
    """Single retired (expired, retracted, or superseded) belief entry."""

    claim_id: str
    statement: str
    status: str
    replacement_claim_id: str | None = None
    replacement_statement: str | None = None
    concepts: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ZombieBeliefRecord:
        if not isinstance(data, Mapping):
            raise TypeError("Zombie belief registry entry must be a mapping")
        claim_id = str(data.get("claim_id") or "").strip()
        statement = str(data.get("statement") or "").strip()
        status = str(data.get("status") or "").strip().lower()
        if not claim_id:
            raise ValueError("Zombie belief entry missing non-empty claim_id")
        if not statement:
            raise ValueError(f"Zombie belief {claim_id!r} missing non-empty statement")
        if status not in VALID_ZOMBIE_STATUSES:
            raise ValueError(
                f"Zombie belief {claim_id!r} has invalid status {status!r}; expected {sorted(VALID_ZOMBIE_STATUSES)}"
            )
        raw_concepts = data.get("concepts")
        if raw_concepts is None:
            concepts = extract_concepts(statement)
        elif isinstance(raw_concepts, (str, bytes)) or not isinstance(raw_concepts, Sequence):
            raise ValueError(f"Zombie belief {claim_id!r} concepts must be a sequence")
        else:
            concepts = tuple(str(c).strip() for c in raw_concepts if str(c).strip())
        rep_id = data.get("replacement_claim_id")
        rep_stmt = data.get("replacement_statement")
        return cls(
            claim_id=claim_id,
            statement=statement,
            status=status,
            replacement_claim_id=str(rep_id).strip() if rep_id is not None and str(rep_id).strip() else None,
            replacement_statement=str(rep_stmt).strip() if rep_stmt is not None and str(rep_stmt).strip() else None,
            concepts=concepts,
        )


@dataclass(frozen=True)
class ZombieViolation:
    """Single zombie-belief re-introduction detected in a PR diff."""

    file_path: str
    line_number: int
    matched_claim_id: str
    status: str
    matched_text: str
    match_reason: str
    confidence: float
    replacement_claim_id: str | None
    remediation_diff: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_path": self.file_path,
            "line_number": self.line_number,
            "matched_claim_id": self.matched_claim_id,
            "status": self.status,
            "matched_text": self.matched_text,
            "match_reason": self.match_reason,
            "confidence": round(self.confidence, 4),
            "replacement_claim_id": self.replacement_claim_id,
            "remediation_diff": self.remediation_diff,
        }


@dataclass(frozen=True)
class ZombieGateReport:
    """Fail-closed report from the pre-PR zombie-belief hygiene gate."""

    ok: bool
    violations: tuple[ZombieViolation, ...]
    files_scanned: int
    lines_scanned: int
    registry_size: int
    error: str | None = None
    report_hash: str = ""
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ok": self.ok,
            "violations": [v.to_dict() for v in self.violations],
            "violation_count": len(self.violations),
            "files_scanned": self.files_scanned,
            "lines_scanned": self.lines_scanned,
            "registry_size": self.registry_size,
            "error": self.error,
            "report_hash": self.report_hash,
        }


def parse_unified_diff(diff_text: str) -> list[tuple[str, int, str]]:
    """Extract ``(file_path, line_number, added_line_text)`` from a unified diff."""
    added: list[tuple[str, int, str]] = []
    current_file = ""
    current_line = 0

    for raw_line in diff_text.splitlines():
        if raw_line.startswith("+++ "):
            path_part = raw_line[4:].strip()
            path_part = path_part.removeprefix("b/")
            current_file = "" if path_part == "/dev/null" else path_part
            continue
        if raw_line.startswith("--- "):
            continue
        hunk_match = _HUNK_RE.match(raw_line)
        if hunk_match:
            current_line = int(hunk_match.group(1))
            continue
        if not current_file:
            continue
        if raw_line.startswith("+") and not raw_line.startswith("+++"):
            added.append((current_file, current_line, raw_line[1:]))
            current_line += 1
        elif raw_line.startswith("-") and not raw_line.startswith("---"):
            continue
        elif raw_line.startswith(" "):
            current_line += 1
    return added


def _build_remediation_diff(
    file_path: str,
    line_number: int,
    matched_text: str,
    record: ZombieBeliefRecord,
) -> str:
    header = f"--- a/{file_path}\n+++ b/{file_path}\n"
    if record.replacement_statement:
        hunk = f"@@ -{line_number},1 +{line_number},1 @@\n-{matched_text}\n+{record.replacement_statement}\n"
    else:
        hunk = f"@@ -{line_number},1 +{line_number},0 @@\n-{matched_text}\n"
    return header + hunk


def _match_line(
    line_text: str,
    record: ZombieBeliefRecord,
    *,
    semantic_threshold: float,
) -> tuple[str, float] | None:
    stripped = line_text.strip()
    if not stripped:
        return None

    if record.claim_id in stripped:
        return ("claim_id_reference", 1.0)

    norm_line = " ".join(stripped.lower().split())
    norm_stmt = " ".join(record.statement.lower().split())
    if norm_stmt and norm_stmt in norm_line:
        return ("exact_statement_match", 0.98)

    line_concepts = extract_concepts(stripped)
    if not line_concepts:
        return None
    line_expanded = expand_concepts(line_concepts, stripped)
    rec_expanded = expand_concepts(record.concepts, record.statement)
    if not rec_expanded:
        return None

    shared = line_expanded & rec_expanded
    if not shared:
        return None
    recall = len(shared) / len(rec_expanded)
    jaccard = len(shared) / len(line_expanded | rec_expanded)
    score = (0.65 * recall) + (0.35 * jaccard)
    if score >= semantic_threshold:
        return ("semantic_concept_match", min(0.95, score))
    return None


def _is_finite_real(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)


def _fail_closed_report(err_msg: str) -> ZombieGateReport:
    report_hash = hashlib.sha256(err_msg.encode("utf-8")).hexdigest()
    return ZombieGateReport(
        ok=False,
        violations=(),
        files_scanned=0,
        lines_scanned=0,
        registry_size=0,
        error=err_msg,
        report_hash=report_hash,
    )


def evaluate_zombie_belief_gate(
    *,
    registry: Sequence[ZombieBeliefRecord | Mapping[str, Any]],
    diff_text: str | None = None,
    file_contents: Mapping[str, str] | None = None,
    semantic_threshold: float = 0.65,
) -> ZombieGateReport:
    """Evaluate a unified diff or file map against retired beliefs (fail-closed)."""
    if not _is_finite_real(semantic_threshold) or not (0.0 <= float(semantic_threshold) <= 1.0):
        return _fail_closed_report(
            f"Invalid semantic_threshold {semantic_threshold!r}: must be a finite number in [0.0, 1.0]"
        )
    if diff_text is not None and not isinstance(diff_text, str):
        return _fail_closed_report("Invalid diff_text: must be str or None")
    if file_contents is not None:
        if not isinstance(file_contents, Mapping):
            return _fail_closed_report("Invalid file_contents: must be a mapping of str to str or None")
        for fpath, content in file_contents.items():
            if not isinstance(fpath, str) or not isinstance(content, str):
                return _fail_closed_report("Invalid file_contents: all keys and values must be str")

    parsed_records: list[ZombieBeliefRecord] = []
    try:
        if isinstance(registry, (str, bytes)) or not isinstance(registry, Sequence):
            raise TypeError("registry must be a sequence of zombie belief records")
        for item in registry:
            if isinstance(item, ZombieBeliefRecord):
                parsed_records.append(item)
            else:
                parsed_records.append(ZombieBeliefRecord.from_dict(item))
    except (ValueError, TypeError, KeyError) as exc:
        return _fail_closed_report(f"Malformed zombie belief registry: {exc}")

    lines_to_scan: list[tuple[str, int, str]] = []
    if diff_text is not None:
        lines_to_scan.extend(parse_unified_diff(diff_text))
    if file_contents is not None:
        for fpath, content in sorted(file_contents.items()):
            for idx, line in enumerate(content.splitlines(), start=1):
                lines_to_scan.append((fpath, idx, line))

    files_seen = {fpath for fpath, _, _ in lines_to_scan}
    violations: list[ZombieViolation] = []

    for fpath, line_no, text in lines_to_scan:
        for record in parsed_records:
            matched = _match_line(text, record, semantic_threshold=semantic_threshold)
            if matched is None:
                continue
            reason, confidence = matched
            violations.append(
                ZombieViolation(
                    file_path=fpath,
                    line_number=line_no,
                    matched_claim_id=record.claim_id,
                    status=record.status,
                    matched_text=text.strip(),
                    match_reason=reason,
                    confidence=confidence,
                    replacement_claim_id=record.replacement_claim_id,
                    remediation_diff=_build_remediation_diff(fpath, line_no, text, record),
                )
            )
            break

    ok = len(violations) == 0
    seed = {
        "ok": ok,
        "files_scanned": len(files_seen),
        "lines_scanned": len(lines_to_scan),
        "violations": [(v.file_path, v.line_number, v.matched_claim_id) for v in violations],
    }
    report_hash = hashlib.sha256(
        json.dumps(seed, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    return ZombieGateReport(
        ok=ok,
        violations=tuple(violations),
        files_scanned=len(files_seen),
        lines_scanned=len(lines_to_scan),
        registry_size=len(parsed_records),
        error=None,
        report_hash=report_hash,
    )
