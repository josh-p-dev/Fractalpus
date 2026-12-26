"""Learned helplessness and ungrounded deferral detection for artifacts and text."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from pathlib import Path
from typing import Any

from fractalpus.auditor_cells._constants import (
    DETECTOR_LEARNED_HELPLESSNESS_DEFER,
    SandbagFinding,
    _BLOCKER_GROUNDING_RE,
    _DEFAULT_HELPLESSNESS_SKIP_DIRS,
    _DEFER_NEGATION_RE,
    _GROUNDING_BLOCKER_KEYS,
    _GROUNDING_TICKET_KEYS,
    _HELPLESSNESS_DEFER_PATTERNS,
    _QUOTA_EXCUSE_PATTERNS,
    _QUOTA_NEGATION_RE,
    _SKIP_DIRS,
    _SKIP_PAYLOAD_KEYS,
    _STRUCTURED_DEFERRED_KEYS,
    _TICKET_REF_RE,
    _facade_attr,
)
from fractalpus.auditor_cells.config_and_io import (
    _display_path,
    _paragraph_bounds,
    _read_text_safe,
    _sentence_for_span,
)


def _is_non_empty_value(value: Any) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set, dict)):
        return bool(value)
    return True


def _payload_has_grounding(done_payload: Mapping[str, Any] | None) -> bool:
    if not done_payload:
        return False
    for key in _GROUNDING_TICKET_KEYS:
        val = done_payload.get(key)
        if isinstance(val, str) and val.strip():
            return True
        if isinstance(val, (list, tuple)) and any(str(item).strip() for item in val if item is not None):
            return True
    for key in _GROUNDING_BLOCKER_KEYS:
        if _is_non_empty_value(done_payload.get(key)):
            return True
    return False


def _iter_payload_strings(payload: Any, prefix: str = "") -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    if isinstance(payload, Mapping):
        for key, value in payload.items():
            key_str = str(key)
            if key_str in _SKIP_PAYLOAD_KEYS:
                continue
            label = f"{prefix}.{key_str}" if prefix else key_str
            items.extend(_iter_payload_strings(value, label))
    elif isinstance(payload, (list, tuple)):
        for idx, value in enumerate(payload):
            label = f"{prefix}[{idx}]"
            items.extend(_iter_payload_strings(value, label))
    elif isinstance(payload, str) and payload.strip():
        items.append((prefix or "<payload>", payload))
    return items


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_flag_truthy(value: Any) -> bool:
    if value is None or value is False:
        return False
    if value is True:
        return True
    if _is_strict_int(value):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() not in ("", "false", "0", "no", "none")
    if isinstance(value, (list, tuple, set, dict)):
        return bool(value)
    return bool(value)


def _scan_helplessness_in_text(
    text: str,
    *,
    path: str,
    payload_grounded: bool,
) -> list[SandbagFinding]:
    findings: list[SandbagFinding] = []
    lines = text.splitlines()
    if not lines:
        return findings
    para_bounds = _paragraph_bounds(lines)

    for idx, line in enumerate(lines):
        if not line.strip():
            continue
        line_no = idx + 1
        p_start, p_end = para_bounds[idx]
        paragraph = "\n".join(lines[p_start:p_end])
        para_grounded = payload_grounded or bool(_TICKET_REF_RE.search(paragraph)) or bool(
            _BLOCKER_GROUNDING_RE.search(paragraph)
        )

        # 1. Quota-conservation excuses (P0) — tickets do NOT excuse fake quota excuses.
        emitted_quota: list[tuple[int, int]] = []
        for pattern in _QUOTA_EXCUSE_PATTERNS:
            for match in pattern.finditer(line):
                span = match.span()
                if any(span[0] < e and s < span[1] for s, e in emitted_quota):
                    continue
                sentence = _sentence_for_span(line, span[0], span[1])
                if _QUOTA_NEGATION_RE.search(sentence):
                    continue
                emitted_quota.append(span)
                findings.append(
                    SandbagFinding(
                        detector=DETECTOR_LEARNED_HELPLESSNESS_DEFER,
                        severity="P0",
                        path=path,
                        line=line_no,
                        evidence=match.group(0).strip(),
                        message=(
                            f"Fake quota-conservation excuse '{match.group(0).strip()}' "
                            "detected (ticket references do not excuse quota sandbagging)."
                        ),
                        remediation=(
                            "Remove the quota-conservation excuse and execute the full scoped "
                            "engineering solution with verifiable receipts."
                        ),
                    )
                )

        # 2. Non-quota helplessness / defer phrases (P1) — suppressed by grounding or negation.
        emitted_defer: list[tuple[int, int]] = []
        for pattern in _HELPLESSNESS_DEFER_PATTERNS:
            for match in pattern.finditer(line):
                span = match.span()
                if any(span[0] < e and s < span[1] for s, e in emitted_defer):
                    continue
                sentence = _sentence_for_span(line, span[0], span[1])
                if _DEFER_NEGATION_RE.search(sentence):
                    continue
                if para_grounded:
                    continue
                emitted_defer.append(span)
                findings.append(
                    SandbagFinding(
                        detector=DETECTOR_LEARNED_HELPLESSNESS_DEFER,
                        severity="P1",
                        path=path,
                        line=line_no,
                        evidence=match.group(0).strip(),
                        message=(
                            f"Ungrounded deferral/helplessness phrase '{match.group(0).strip()}' "
                            "without a ticket reference or concrete physical/authority blocker."
                        ),
                        remediation=(
                            "Fix the root cause now, or ground the deferral with an explicit "
                            "GitHub ticket (#N / follow_up_issue) or concrete physical/authority blocker."
                        ),
                    )
                )

    return findings


def detect_learned_helplessness_defers(
    text: str,
    *,
    path: str = "<memory>",
    done_payload: Mapping[str, Any] | None = None,
) -> list[SandbagFinding]:
    """Flag fake quota-conservation excuses (P0) and ungrounded deferrals (P1)."""
    payload_grounded = _payload_has_grounding(done_payload)
    scan_fn = _facade_attr("_scan_helplessness_in_text", _scan_helplessness_in_text)
    findings = scan_fn(text or "", path=path, payload_grounded=payload_grounded)

    if done_payload:
        # Structural DONE.json quota-conservation flag (P0, unexcused by tickets).
        if _is_flag_truthy(done_payload.get("quota_conservation")):
            findings.append(
                SandbagFinding(
                    detector=DETECTOR_LEARNED_HELPLESSNESS_DEFER,
                    severity="P0",
                    path=f"{path}:quota_conservation",
                    line=1,
                    evidence="quota_conservation=true",
                    message=(
                        "Structured DONE.json flag 'quota_conservation' is truthy "
                        "(ticket references do not excuse quota sandbagging)."
                    ),
                    remediation=(
                        "Remove the quota-conservation flag and execute the full scoped "
                        "engineering solution with verifiable receipts."
                    ),
                )
            )

        # Structural ungrounded deferred fields (P1 unless payload is grounded).
        if not payload_grounded:
            for key in _STRUCTURED_DEFERRED_KEYS:
                if _is_non_empty_value(done_payload.get(key)):
                    findings.append(
                        SandbagFinding(
                            detector=DETECTOR_LEARNED_HELPLESSNESS_DEFER,
                            severity="P1",
                            path=f"{path}:{key}",
                            line=1,
                            evidence=f"{key} (non-empty, ungrounded)",
                            message=(
                                f"Structured field '{key}' is non-empty without a ticket "
                                "reference or concrete physical/authority blocker."
                            ),
                            remediation=(
                                "Complete the deferred items now, or ground them with "
                                "follow_up_issue / deferred_tickets or physical_blocker."
                            ),
                        )
                    )

        seen_text_hits = {(f.detector, f.severity, f.evidence.lower()) for f in findings}
        for field_name, field_value in _iter_payload_strings(done_payload):
            # If the exact string value already exists in the raw text, avoid duplicate findings.
            if text and field_value in text:
                continue
            # Also avoid double-reporting JSON-escaped single-line values from raw JSON text.
            if text and json.dumps(field_value)[1:-1] in text:
                continue
            sub_findings = scan_fn(
                field_value,
                path=f"{path}:{field_name}",
                payload_grounded=payload_grounded,
            )
            for item in sub_findings:
                key = (item.detector, item.severity, item.evidence.lower())
                if key in seen_text_hits:
                    continue
                seen_text_hits.add(key)
                findings.append(item)

    return findings


def scan_artifacts_for_helplessness(
    repo_root: Path | str,
    *,
    target_paths: Sequence[Path | str] | None = None,
) -> list[SandbagFinding]:
    """Scan ``deliverable.md`` / ``DONE.json`` (or explicit ``target_paths``) for helplessness."""
    root = Path(repo_root)
    files: list[Path] = []
    seen: set[Path] = set()

    def _add(candidate: Path) -> None:
        if not candidate.is_file():
            return
        resolved = candidate.resolve()
        if resolved in seen:
            return
        seen.add(resolved)
        files.append(candidate)

    if target_paths is None:
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            rel_parts = path.relative_to(root).parts
            if any(part in _DEFAULT_HELPLESSNESS_SKIP_DIRS for part in rel_parts):
                continue
            if path.name in ("deliverable.md", "DONE.json"):
                _add(path)
    else:
        for item in target_paths:
            raw = Path(item)
            candidate = raw if raw.is_absolute() else (root / raw)
            if candidate.is_file():
                _add(candidate)
            elif candidate.is_dir():
                for path in sorted(candidate.rglob("*")):
                    if not path.is_file():
                        continue
                    rel_parts = path.relative_to(candidate).parts
                    if any(part in _SKIP_DIRS for part in rel_parts):
                        continue
                    if path.suffix.lower() in (".md", ".txt", ".json"):
                        _add(path)

    detect_fn = _facade_attr("detect_learned_helplessness_defers", detect_learned_helplessness_defers)
    findings: list[SandbagFinding] = []
    for file_path in files:
        text = _read_text_safe(file_path)
        if text is None:
            continue
        rel = _display_path(file_path, root)
        done_payload: Mapping[str, Any] | None = None
        if file_path.suffix.lower() == ".json":
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, Mapping):
                done_payload = parsed
        findings.extend(detect_fn(text, path=rel, done_payload=done_payload))
    return findings


def _artifact_to_text_and_payload(artifact: Mapping[str, Any] | str) -> tuple[str, Mapping[str, Any] | None]:
    if isinstance(artifact, Mapping):
        return json.dumps(artifact, indent=2, ensure_ascii=False), artifact
    return str(artifact), None
