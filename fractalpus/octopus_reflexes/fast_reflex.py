"""Fast (<10ms) pure-stdlib edit reflex orchestrating three guard organs.

Organs invoked per edit/diff:
1. ``oss_shield`` (plus Bucket-A secrets & forbidden-path rules — blocking)
2. ``elegance_gate`` (AST elegance & god-file drift — advisory)
3. ``anti_sandbag_auditor`` (read-only invented-cap & hard-cap slop — advisory)

Every organ emits honest ``invoked`` + ``effective`` receipts to the
capability ledger via ``fractalpus.octopus_reflexes.ledger``.
"""

from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from fractalpus import anti_sandbag_auditor, elegance_gate, oss_shield
from fractalpus.octopus_reflexes.ledger import emit_organ_receipt

__all__ = [
    "FastReflexResult",
    "run_fast_edit_reflex",
]

_GOD_FILE_LINE_THRESHOLD = 600
_DIFF_PATH_RE = re.compile(r"^(?:\+\+\+ b/|diff --git a/\S+ b/)(.+)$", re.MULTILINE)
_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")

_BUCKET_A_SECRET_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "SEC-GHP",
        re.compile(r"\bghp_[A-Za-z0-9]{20,}"),
        "GitHub personal access token detected (Bucket A).",
    ),
    (
        "SEC-GHPAT",
        re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
        "GitHub fine-grained PAT detected (Bucket A).",
    ),
    (
        "SEC-SK",
        re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
        "API secret key (sk-*) detected (Bucket A).",
    ),
    (
        "SEC-AIZA",
        re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"),
        "Google API key (AIza*) detected (Bucket A).",
    ),
    (
        "SEC-AKIA",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "AWS access key ID (AKIA*) detected (Bucket A).",
    ),
    (
        "SEC-XOX",
        re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
        "Slack token (xox*-*) detected (Bucket A).",
    ),
    (
        "SEC-PRIVKEY",
        re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"),
        "Private key block detected (Bucket A).",
    ),
)

_FORBIDDEN_ENV_TEMPLATES: frozenset[str] = frozenset(
    {".env.example", ".env.template", ".env.sample", ".env.dist"}
)
_FORBIDDEN_EXACT_NAMES: frozenset[str] = frozenset(
    {"id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "credentials.json", "secrets.json"}
)
_FORBIDDEN_SUFFIXES: tuple[str, ...] = (".pem", ".key", ".p12", ".pfx")

_HARD_CAP_CONST_RE = re.compile(
    r"\b(?:HARD_CAP_[A-Z0-9_]*|MAX_TABS|MAX_WORKERS|MAX_PARALLEL(?:_[A-Z0-9_]*)?|"
    r"MAX_CONCURRENT(?:_[A-Z0-9_]*)?|MAX_LANES|MAX_SUBAGENTS|MAX_AGENTS)\b\s*[:=]\s*\d+",
)
_INVENTED_CAP_PROSE_RE = re.compile(
    r"\b(?:max(?:imum)?|at\s+most|no\s+more\s+than|cap(?:ped)?\s+at|limit(?:ed)?\s+to)"
    r"\s+\d+\s+(?:parallel\s+|concurrent\s+|active\s+)?"
    r"(?:L[0-3](?:'?s)?|workers?|sub-?agents?|agents?|lanes?|slots?|tabs?)\b",
    re.IGNORECASE,
)
_NEGATION_RE = re.compile(
    r"\b(?:never|no\s+(?:artificial|invented|slot|parallel|concurrency)|"
    r"zero\s+(?:artificial|invented|slot|parallel|concurrency|caps?)|"
    r"forbid|ban|eradicate|anti-?pattern|reject|without\s+caps?)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class FastReflexResult:
    """Structured result from a fast edit reflex execution."""

    passed: bool
    blocked: bool
    elapsed_ms: float
    oss_shield: dict[str, Any]
    elegance_gate: dict[str, Any]
    anti_sandbag: dict[str, Any]
    advisories: list[str]
    block_reasons: list[str]
    ledger_events: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        """Serialize the reflex result to a JSON-safe dictionary."""
        return {
            "passed": self.passed,
            "blocked": self.blocked,
            "elapsed_ms": self.elapsed_ms,
            "oss_shield": self.oss_shield,
            "elegance_gate": self.elegance_gate,
            "anti_sandbag": self.anti_sandbag,
            "advisories": list(self.advisories),
            "block_reasons": list(self.block_reasons),
            "ledger_events": list(self.ledger_events),
        }


def _norm_rel(raw: str | Path, root: Path) -> str:
    text = str(raw).replace("\\", "/")
    p = Path(raw)
    if p.is_absolute():
        try:
            text = p.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            text = p.as_posix()
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/")


def _is_forbidden_path(rel_path: str) -> bool:
    name = PurePosixPath(rel_path.replace("\\", "/")).name.lower()
    if not name:
        return False
    if name in _FORBIDDEN_EXACT_NAMES:
        return True
    if name == ".env" or (name.startswith(".env.") and name not in _FORBIDDEN_ENV_TEMPLATES):
        return True
    return name.endswith(_FORBIDDEN_SUFFIXES)


def _extract_diff_paths(diff_text: str) -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()
    for match in _DIFF_PATH_RE.finditer(diff_text):
        candidate = match.group(1).strip()
        if candidate == "/dev/null" or not candidate:
            continue
        norm = candidate.replace("\\", "/").lstrip("/")
        if norm not in seen:
            seen.add(norm)
            paths.append(norm)
    return paths


def _extract_added_lines(diff_text: str) -> list[tuple[str, int, str]]:
    """Return ``(path, line_no, added_line_text)`` tuples from unified diff."""
    results: list[tuple[str, int, str]] = []
    current_path = "diff"
    line_no = 0
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            parts = line.split()
            if len(parts) >= 4 and parts[3].startswith("b/"):
                current_path = parts[3][2:]
            continue
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target != "/dev/null":
                current_path = target[2:] if target.startswith("b/") else target
            continue
        m = _HUNK_HEADER_RE.match(line)
        if m:
            line_no = int(m.group(1))
            continue
        if line.startswith("+") and not line.startswith("+++"):
            results.append((current_path, line_no, line[1:]))
            line_no += 1
        elif not line.startswith("-") and line.startswith(" "):
            line_no += 1
    return results


def _scan_bucket_a_secrets(text: str, source: str) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for idx, line in enumerate(text.splitlines(), start=1):
        for rule_id, pattern, msg in _BUCKET_A_SECRET_RULES:
            if pattern.search(line):
                hits.append(
                    {
                        "category": "bucket_a_secret",
                        "rule_id": rule_id,
                        "severity": "BLOCK",
                        "source": source,
                        "line": idx,
                        "excerpt": "[REDACTED_SECRET_MATCH]",
                        "message": msg,
                    }
                )
    return hits


def _run_oss_shield_organ(
    *,
    root: Path,
    norm_paths: list[str],
    diff_text: str | None,
    contents: dict[str, str],
) -> tuple[dict[str, Any], list[str], float, int]:
    t0 = time.perf_counter()
    findings: list[dict[str, Any]] = []
    sensitive_paths: list[str] = []
    block_reasons: list[str] = []

    if norm_paths:
        # Avoid re-reading files already supplied in memory.
        disk_needed = any(p not in contents for p in norm_paths)
        path_findings, path_sensitive = oss_shield.scan_paths(
            norm_paths, repo_root=root if disk_needed else None
        )
        findings.extend(f.to_dict() for f in path_findings)
        sensitive_paths.extend(path_sensitive)

    for rel in norm_paths:
        if _is_forbidden_path(rel):
            msg = f"Bucket-A forbidden path touched: {rel}"
            findings.append(
                {
                    "category": "forbidden_path",
                    "rule_id": "SEC-PATH",
                    "severity": "BLOCK",
                    "source": rel,
                    "line": None,
                    "excerpt": rel,
                    "message": msg,
                }
            )

    if diff_text:
        diff_findings, diff_sensitive = oss_shield.scan_diff(diff_text)
        findings.extend(f.to_dict() for f in diff_findings)
        sensitive_paths.extend(diff_sensitive)
        added_lines = _extract_added_lines(diff_text)
        for src, line_no, added in added_lines:
            for rule_id, pattern, msg in _BUCKET_A_SECRET_RULES:
                if pattern.search(added):
                    findings.append(
                        {
                            "category": "bucket_a_secret",
                            "rule_id": rule_id,
                            "severity": "BLOCK",
                            "source": src,
                            "line": line_no,
                            "excerpt": "[REDACTED_SECRET_MATCH]",
                            "message": msg,
                        }
                    )

    for rel, text in contents.items():
        text_findings = oss_shield.scan_text(text, source=rel, allow_leading_bom=True)
        findings.extend(f.to_dict() for f in text_findings)
        findings.extend(_scan_bucket_a_secrets(text, rel))

    for f in findings:
        if f.get("severity") == "BLOCK":
            reason = f"[{f.get('rule_id', 'BLOCK')}] {f.get('source', '')}: {f.get('message', '')}".strip()
            if reason not in block_reasons:
                block_reasons.append(reason)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    violations = sum(1 for f in findings if f.get("severity") == "BLOCK")
    report = {
        "verdict": "BLOCK" if block_reasons else ("REVIEW_REQUIRED" if findings else "ALLOW"),
        "blocked": bool(block_reasons),
        "findings_count": len(findings),
        "violations_caught": violations,
        "sensitive_paths": sorted(set(sensitive_paths)),
        "findings": findings,
        "elapsed_ms": round(elapsed_ms, 3),
    }
    return report, block_reasons, elapsed_ms, len(norm_paths)


def _run_elegance_organ(
    *,
    root: Path,
    norm_paths: list[str],
    contents: dict[str, str],
) -> tuple[dict[str, Any], list[str], float, int]:
    t0 = time.perf_counter()
    py_sources: dict[str, str] = {}
    for rel, text in contents.items():
        if rel.endswith(".py"):
            py_sources[rel] = text
    for rel in norm_paths:
        if rel.endswith(".py") and rel not in py_sources:
            candidate = root / rel
            if candidate.is_file():
                try:
                    py_sources[rel] = candidate.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue

    reports: list[dict[str, Any]] = []
    advisories: list[str] = []
    total_p1 = 0
    total_p2 = 0
    min_score = 100

    for rel, source in py_sources.items():
        rep = elegance_gate.analyze_source_elegance(source, path=rel)
        reports.append(rep)
        total_p1 += int(rep.get("p1_count", 0))
        total_p2 += int(rep.get("p2_count", 0))
        score = int(rep.get("elegance_score", 100))
        if score < min_score:
            min_score = score
        metrics = rep.get("metrics") or {}
        line_count = int(metrics.get("line_count", 0))
        if line_count > _GOD_FILE_LINE_THRESHOLD:
            advisories.append(
                f"elegance_gate: god-file drift in {rel} ({line_count} lines > {_GOD_FILE_LINE_THRESHOLD})."
            )
        for finding in rep.get("findings", ()):
            sev = str(finding.get("severity", "p2")).upper()
            rule = finding.get("rule", "style")
            msg = finding.get("message", "")
            advisories.append(f"elegance_gate [{sev}] {rel}:{finding.get('line', 0)} ({rule}): {msg}")

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    summary = {
        "files_checked": len(py_sources),
        "p1_count": total_p1,
        "p2_count": total_p2,
        "findings_count": total_p1 + total_p2,
        "min_score": min_score if py_sources else 100,
        "reports": reports,
        "elapsed_ms": round(elapsed_ms, 3),
    }
    return summary, advisories, elapsed_ms, len(py_sources)


def _scan_text_for_caps(text: str, source: str) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for idx, line in enumerate(text.splitlines(), start=1):
        if _NEGATION_RE.search(line):
            continue
        if _HARD_CAP_CONST_RE.search(line) or _INVENTED_CAP_PROSE_RE.search(line):
            hits.append(
                {
                    "detector": anti_sandbag_auditor.DETECTOR_INVENTED_PARALLEL_CAP,
                    "severity": "p1",
                    "path": source,
                    "line": idx,
                    "evidence": line.strip()[:160],
                    "message": "Potential invented concurrency/slot cap detected.",
                }
            )
    return hits


def _run_anti_sandbag_organ(
    *,
    root: Path,
    norm_paths: list[str],
    diff_text: str | None,
    contents: dict[str, str],
) -> tuple[dict[str, Any], list[str], float, int]:
    t0 = time.perf_counter()
    findings: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, int, str]] = set()

    def _add(item: dict[str, Any]) -> None:
        key = (str(item.get("path", "")), int(item.get("line", 0) or 0), str(item.get("detector", "")))
        if key not in seen_keys:
            seen_keys.add(key)
            findings.append(item)

    # Read-only public API invocation on in-memory Python content.
    for rel, text in contents.items():
        if rel.endswith(".py"):
            for ev in anti_sandbag_auditor.extract_hard_cap_ast_evidence(text, path=rel):
                _add(
                    {
                        "detector": anti_sandbag_auditor.DETECTOR_INVENTED_PARALLEL_CAP,
                        "severity": "p1",
                        "path": ev.get("path", rel),
                        "line": ev.get("line", 0),
                        "evidence": str(ev.get("snippet", ""))[:160],
                        "message": f"AST hard-cap evidence ({ev.get('pattern_kind', 'hard_cap')}).",
                    }
                )
        for hit in _scan_text_for_caps(text, rel):
            _add(hit)

    if diff_text:
        for src, line_no, added in _extract_added_lines(diff_text):
            if _NEGATION_RE.search(added):
                continue
            if _HARD_CAP_CONST_RE.search(added) or _INVENTED_CAP_PROSE_RE.search(added):
                _add(
                    {
                        "detector": anti_sandbag_auditor.DETECTOR_INVENTED_PARALLEL_CAP,
                        "severity": "p1",
                        "path": src,
                        "line": line_no,
                        "evidence": added.strip()[:160],
                        "message": "Potential invented concurrency/slot cap in diff.",
                    }
                )

    # Read-only public API invocation on existing disk targets.
    disk_targets = [root / rel for rel in norm_paths if (root / rel).is_file()]
    if disk_targets:
        for sf in anti_sandbag_auditor.detect_invented_parallel_caps(root, target_paths=disk_targets):
            _add(sf.to_dict())
        py_targets = [p for p in disk_targets if p.suffix == ".py"]
        if py_targets:
            for sf in anti_sandbag_auditor.scan_python_for_hard_cap_slop(root, target_paths=py_targets):
                _add(sf.to_dict())

    advisories = [
        f"anti_sandbag_auditor [{f.get('detector', 'CAP')}] {f.get('path', '')}:{f.get('line', 0)}: {f.get('message', '')}"
        for f in findings
    ]
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    summary = {
        "files_checked": len(norm_paths),
        "findings_count": len(findings),
        "violations_caught": len(findings),
        "findings": findings,
        "elapsed_ms": round(elapsed_ms, 3),
    }
    return summary, advisories, elapsed_ms, len(norm_paths)


def run_fast_edit_reflex(
    *,
    repo_root: Path | str,
    changed_files: list[str | Path] | None = None,
    diff_text: str | None = None,
    file_contents: dict[str, str] | None = None,
    ledger_path: Path | str | None = None,
    execution_id: str | None = None,
) -> FastReflexResult:
    """Run the fast edit reflex across oss_shield, elegance_gate, and anti_sandbag_auditor."""
    t_total = time.perf_counter()
    root = Path(repo_root)
    exec_id = execution_id or uuid.uuid4().hex
    target_ledger = Path(ledger_path) if ledger_path is not None else (root / ".ops" / "capability_ledger.jsonl")

    contents: dict[str, str] = {}
    if file_contents:
        for k, v in file_contents.items():
            contents[_norm_rel(k, root)] = v

    norm_paths: list[str] = []
    seen_paths: set[str] = set()
    for candidate in [
        *(_norm_rel(p, root) for p in (changed_files or ())),
        *contents.keys(),
        *(_extract_diff_paths(diff_text) if diff_text else ()),
    ]:
        if candidate and candidate not in seen_paths:
            seen_paths.add(candidate)
            norm_paths.append(candidate)

    oss_report, block_reasons, oss_ms, oss_files = _run_oss_shield_organ(
        root=root,
        norm_paths=norm_paths,
        diff_text=diff_text,
        contents=contents,
    )
    elegance_report, elegance_advisories, elegance_ms, elegance_files = _run_elegance_organ(
        root=root,
        norm_paths=norm_paths,
        contents=contents,
    )
    sandbag_report, sandbag_advisories, sandbag_ms, sandbag_files = _run_anti_sandbag_organ(
        root=root,
        norm_paths=norm_paths,
        diff_text=diff_text,
        contents=contents,
    )

    ledger_events: list[dict[str, Any]] = []
    for organ, elapsed, detail in (
        (
            "oss_shield",
            oss_ms,
            {
                "violations_caught": oss_report["violations_caught"],
                "findings_count": oss_report["findings_count"],
                "files_checked": oss_files,
                "blocked": oss_report["blocked"],
            },
        ),
        (
            "elegance_gate",
            elegance_ms,
            {
                "findings_count": elegance_report["findings_count"],
                "p1_count": elegance_report["p1_count"],
                "p2_count": elegance_report["p2_count"],
                "files_checked": elegance_files,
            },
        ),
        (
            "anti_sandbag_auditor",
            sandbag_ms,
            {
                "violations_caught": sandbag_report["violations_caught"],
                "findings_count": sandbag_report["findings_count"],
                "files_checked": sandbag_files,
            },
        ),
    ):
        receipt = emit_organ_receipt(
            target_ledger,
            organ=organ,
            execution_id=exec_id,
            elapsed_ms=elapsed,
            effective=True,
            detail=detail,
        )
        ledger_events.extend(receipt["events"])

    blocked = bool(block_reasons)
    total_ms = round((time.perf_counter() - t_total) * 1000.0, 3)
    return FastReflexResult(
        passed=not blocked,
        blocked=blocked,
        elapsed_ms=total_ms,
        oss_shield=oss_report,
        elegance_gate=elegance_report,
        anti_sandbag=sandbag_report,
        advisories=[*elegance_advisories, *sandbag_advisories],
        block_reasons=block_reasons,
        ledger_events=ledger_events,
    )
