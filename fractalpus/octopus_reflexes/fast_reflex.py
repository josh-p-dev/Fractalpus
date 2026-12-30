"""Full-content Bucket-A checks before edits, advisory analyzers after edits."""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any

from fractalpus import oss_shield
from fractalpus.octopus_reflexes.ledger import emit_organ_receipt
from fractalpus.octopus_reflexes.paths import diff_paths, repo_path

__all__ = [
    "FastReflexResult",
    "run_fast_edit_reflex",
]

_GOD_FILE_LINE_THRESHOLD = 600
_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")

_BUCKET_A_SECRET_RULES: tuple[tuple[str, str, re.Pattern[str], str], ...] = (
    (
        "SEC-GHP", "ghp_",
        re.compile(r"\bghp_[A-Za-z0-9]{20,}"),
        "GitHub personal access token detected (Bucket A).",
    ),
    (
        "SEC-GHPAT", "github_pat_",
        re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
        "GitHub fine-grained PAT detected (Bucket A).",
    ),
    (
        "SEC-SK", "sk-",
        re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
        "API secret key (sk-*) detected (Bucket A).",
    ),
    (
        "SEC-AIZA", "AIza",
        re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"),
        "Google API key (AIza*) detected (Bucket A).",
    ),
    (
        "SEC-AKIA", "AKIA",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "AWS access key ID (AKIA*) detected (Bucket A).",
    ),
    (
        "SEC-XOX", "xox",
        re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
        "Slack token (xox*-*) detected (Bucket A).",
    ),
    (
        "SEC-PRIVKEY", "-----BEGIN ",
        re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"),
        "Private key block detected (Bucket A).",
    ),
)

# Treat literal shell redirects as names only. Never open a redirect target.
_REDIRECT_RE = re.compile(
    r""">[>|&]?\s*(?:"([^"]+)"|'([^']+)'|([^\s;&|<>()'"]+))"""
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
    ledger_warnings: list[str]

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
            "ledger_warnings": list(self.ledger_warnings),
        }


def _is_forbidden_path(rel_path: str) -> bool:
    """Classify edit paths and literal shell redirection destinations."""
    # Windows ignores trailing dots/spaces and permits named streams.
    basename = PureWindowsPath(rel_path).name.lower().rstrip(" .")
    return any(
        name in _FORBIDDEN_EXACT_NAMES or name == ".env"
        or (name.startswith(".env.") and name not in _FORBIDDEN_ENV_TEMPLATES)
        or name.endswith(_FORBIDDEN_SUFFIXES)
        for name in (basename, basename.partition(":")[0].rstrip(" ."))
    )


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
    seen_rule_lines: set[tuple[str, int]] | None = None
    for rule_id, prefix, pattern, msg in _BUCKET_A_SECRET_RULES:
        pos = text.find(prefix)
        if pos == -1:
            continue
        plen = len(prefix)
        while pos != -1:
            if pattern.match(text, pos):
                line_no = text.count("\n", 0, pos) + 1
                if seen_rule_lines is None:
                    seen_rule_lines = set()
                key = (rule_id, line_no)
                if key not in seen_rule_lines:
                    seen_rule_lines.add(key)
                    hits.append(
                        {
                            "category": "bucket_a_secret",
                            "rule_id": rule_id,
                            "severity": "BLOCK",
                            "source": source,
                            "line": line_no,
                            "excerpt": "[REDACTED_SECRET_MATCH]",
                            "message": msg,
                        }
                    )
            pos = text.find(prefix, pos + plen)
    if len(hits) > 1:
        hits.sort(key=lambda h: h["line"])
    return hits


def _run_oss_shield_organ(
    *,
    norm_paths: list[str],
    diff_text: str | None,
    contents: dict[str, str],
    command: str | None,
) -> tuple[dict[str, Any], list[str]]:
    t0 = time.perf_counter()
    findings: list[dict[str, Any]] = []
    sensitive_paths: list[str] = []
    block_reasons: list[str] = []

    if norm_paths:
        path_findings, path_sensitive = oss_shield.scan_paths(norm_paths)
        findings.extend(f.to_dict() for f in path_findings)
        sensitive_paths.extend(path_sensitive)

    redirects = [
        next(group for group in match.groups() if group)
        for match in _REDIRECT_RE.finditer(command or "")
    ]
    for rel in [*norm_paths, *redirects]:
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
        for src, line_no, added in _extract_added_lines(diff_text):
            for hit in _scan_bucket_a_secrets(added, src):
                findings.append({**hit, "line": line_no})

    if command:
        findings.extend(f.to_dict() for f in oss_shield.scan_text(command, source="command"))
        findings.extend(_scan_bucket_a_secrets(command, "command"))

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
    return report, block_reasons


def _run_elegance_organ(contents: dict[str, str]) -> tuple[dict[str, Any], list[str]]:
    from fractalpus import elegance_gate

    t0 = time.perf_counter()
    py_sources = {rel: text for rel, text in contents.items() if rel.endswith(".py")}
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
    return summary, advisories


def _scan_text_for_caps(text: str, source: str) -> list[dict[str, Any]]:
    from fractalpus import anti_sandbag_auditor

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
    disk_targets: list[Path],
    diff_text: str | None,
    contents: dict[str, str],
) -> tuple[dict[str, Any], list[str]]:
    from fractalpus import anti_sandbag_auditor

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
            for detector, extract in (
                (anti_sandbag_auditor.DETECTOR_INVENTED_PARALLEL_CAP,
                 anti_sandbag_auditor.extract_hard_cap_ast_evidence),
                (anti_sandbag_auditor.DETECTOR_TDD_THEATER,
                 anti_sandbag_auditor.extract_tdd_theater_ast_evidence),
            ):
                for ev in extract(text, path=rel):
                    _add({
                        "detector": detector,
                        "severity": "p1",
                        "path": rel,
                        "line": ev["line"],
                        "evidence": ev["snippet"][:160],
                        "message": f"AST evidence ({ev['kind']}).",
                    })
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

    if disk_targets:
        # This analyzer also reads the repository topology configuration.
        repo_path(root, "fractalpus.config.json")
        repo_path(root, ".ops/fractalpus.json")
        for sf in anti_sandbag_auditor.detect_invented_parallel_caps(root, target_paths=disk_targets):
            _add(sf.to_dict())

    advisories = [
        f"anti_sandbag_auditor [{f.get('detector', 'CAP')}] {f.get('path', '')}:{f.get('line', 0)}: {f.get('message', '')}"
        for f in findings
    ]
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    summary = {
        "files_checked": len(contents),
        "findings_count": len(findings),
        "violations_caught": len(findings),
        "findings": findings,
        "elapsed_ms": round(elapsed_ms, 3),
    }
    return summary, advisories


def _mission_wave_id(repo_root: Path) -> str:
    """Read the active, unsuperseded mission wave for both ledger writers."""
    mission_path = repo_root / ".ops" / "MISSION.json"
    try:
        data = json.loads(mission_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return ""
    if (
        not isinstance(data, dict)
        or str(data.get("status") or "").strip().lower() != "active"
        or data.get("superseded_by") is not None
    ):
        return ""
    active_wave = data.get("active_wave")
    if isinstance(active_wave, dict):
        for key in ("wave", "wave_id", "id"):
            val = str(active_wave.get(key) or "").strip()
            if val:
                return val
    for key in ("wave_id", "active_wave_id"):
        val = str(data.get(key) or "").strip()
        if val:
            return val
    rev = data.get("revision")
    if isinstance(rev, int) and not isinstance(rev, bool) and rev > 0:
        return f"rev{rev}"
    return ""


def _resolve_wave_id(repo_root: Path, explicit_wave_id: str | None = None) -> str:
    """Resolve active wave_id from explicit arg, env, active MISSION.json, or release fallback."""
    if explicit_wave_id and str(explicit_wave_id).strip():
        return str(explicit_wave_id).strip()
    env_wave = os.environ.get("FRACTALPUS_WAVE_ID", "").strip()
    if env_wave:
        return env_wave
    mission_wave = _mission_wave_id(repo_root)
    if mission_wave:
        return mission_wave
    return _release_wave_id() or "release-untagged"


def _release_wave_id() -> str:
    """Group live executions without mission metadata by installed release."""
    import fractalpus

    ver = str(getattr(fractalpus, "__version__", "") or "").strip()
    return f"release-v{ver.lstrip('v')}" if ver else ""


def run_fast_edit_reflex(
    *,
    repo_root: Path | str,
    changed_files: list[str | Path] | None = None,
    diff_text: str | None = None,
    file_contents: dict[str, str] | None = None,
    ledger_path: Path | str | None = None,
    execution_id: str | None = None,
    command: str | None = None,
    pre_tool_use: bool = False,
    wave_id: str | None = None,
    run_proof_check: bool = False,
    capture_failure: bool = False,
    failure_source: str | None = None,
) -> FastReflexResult:
    """Run mandatory checks. Explicit scans and PostToolUse also run full advisories."""
    t_total = time.perf_counter()
    root = Path(repo_root).resolve()
    exec_id = execution_id or uuid.uuid4().hex
    target_ledger = repo_path(root, ledger_path or ".ops/capability_ledger.jsonl")

    # Resolve all inputs before reading any of them. Check both ends of an
    # in-repo link so neither an alias nor its target can hide a forbidden name.
    supplied = file_contents or {}
    labels: dict[str | Path, str] = {}
    targets: dict[str, Path] = {}
    for raw in dict.fromkeys([*(changed_files or ()), *supplied, *diff_paths(diff_text or "")]):
        if pre_tool_use:
            # External absolute names are scan labels only. Never resolve them
            # or add them to disk targets, even on a different host OS.
            candidate = Path(str(raw).replace("\\", "/"))
            absolute = candidate.is_absolute() or PureWindowsPath(raw).is_absolute()
            if absolute and not candidate.is_relative_to(root):
                labels[raw] = str(raw)
                continue
        target = repo_path(root, raw)
        rel = target.relative_to(root).as_posix()
        labels[raw] = rel
        targets[rel] = target
    paths = dict.fromkeys(labels.values())
    for raw in labels:
        if _is_forbidden_path(str(raw)):
            paths[str(raw)] = None
    contents: dict[str, str] = {}
    for raw, text in supplied.items():
        rel = labels[raw]
        if rel in contents:
            raise ValueError(f"Conflicting file contents for {rel}")
        contents[rel] = text

    disk_targets: list[Path] = []
    if not pre_tool_use:
        for rel, target in targets.items():
            if rel not in contents and target.is_file() and not _is_forbidden_path(rel):
                contents[rel] = target.read_text(encoding="utf-8", errors="replace")
                disk_targets.append(target)

    oss_report, block_reasons = _run_oss_shield_organ(
        norm_paths=list(paths), diff_text=diff_text, contents=contents, command=command,
    )
    oss_report["files_checked"] = len(contents)
    blocked = bool(block_reasons)
    advisories: list[str] = []
    reports = {"oss_shield": oss_report}
    elegance_report = {"files_checked": 0, "deferred": pre_tool_use and not blocked}
    sandbag_report = dict(elegance_report)
    if pre_tool_use:
        if not blocked and any(path.endswith(".py") for path in paths):
            advisories.append("Python quality analysis deferred to PostToolUse.")
    else:
        elegance_report, elegance_advisories = _run_elegance_organ(contents)
        sandbag_report, sandbag_advisories = _run_anti_sandbag_organ(
            root=root, disk_targets=disk_targets, diff_text=diff_text, contents=contents,
        )
        advisories.extend(elegance_advisories)
        advisories.extend(sandbag_advisories)
        reports.update(elegance_gate=elegance_report, anti_sandbag_auditor=sandbag_report)

    ledger_events: list[dict[str, Any]] = []
    ledger_warnings: list[str] = []
    resolved_wave_id = _resolve_wave_id(root, wave_id)
    for organ, report in reports.items():
        findings_count = int(report.get("findings_count", 0) or 0)
        violations_caught = int(report.get("violations_caught", 0) or 0)
        organ_blocked = bool(report.get("blocked", False))
        caught = organ_blocked or findings_count > 0 or violations_caught > 0
        detail: dict[str, Any] = {
            key: report[key]
            for key in ("findings_count", "files_checked", "violations_caught", "blocked", "p1_count", "p2_count")
            if key in report
        }
        detail["wave_id"] = resolved_wave_id
        if organ == "oss_shield":
            detail["organ_role"] = "prevention_guard"
            detail["bucket"] = "A"
        else:
            detail["organ_role"] = "productivity_organ"
        if caught:
            detail["measured_benefit"] = {
                "violations_caught": violations_caught,
                "findings_count": findings_count,
                "blocked": organ_blocked,
            }
        consumer_id = f"octopus_reflexes.fast_reflex.{organ}.consumer"
        activation_mechanism = (
            f"{'pre_tool_use' if pre_tool_use else 'post_tool_use'}:fractalpus.octopus_reflexes.fast_reflex"
        )
        if caught:
            behavioral_delta: dict[str, Any] = {
                "changed": True,
                "receipt_id": f"{exec_id}:{organ}",
                "violations_caught": violations_caught,
                "findings_count": findings_count,
                "blocked": organ_blocked,
                "provenance": "live_execution",
            }
            if organ_blocked:
                behavioral_delta["decision_changed"] = True
        else:
            behavioral_delta = {"changed": False}
        if organ == "oss_shield":
            measured_chars = (
                sum(len(t) for t in contents.values())
                + len(diff_text or "")
                + len(command or "")
                + sum(len(p) for p in paths)
            )
        elif organ == "elegance_gate":
            measured_chars = sum(len(t) for rel, t in contents.items() if rel.endswith(".py"))
        else:
            measured_chars = sum(len(t) for t in contents.values()) + len(diff_text or "")
        receipt = emit_organ_receipt(
            target_ledger,
            organ=organ,
            execution_id=exec_id,
            elapsed_ms=report["elapsed_ms"],
            effective=caught,
            detail=detail,
            tokens_saved_est=max(0, measured_chars // 4),
            consumer_id=consumer_id,
            activation_mechanism=activation_mechanism,
            behavioral_delta=behavioral_delta,
        )
        if receipt["ok"]:
            ledger_events.extend(receipt["events"])
        else:
            ledger_warnings.append(f"{organ}: {receipt['warning']}")

    if not pre_tool_use and (run_proof_check or capture_failure):
        from fractalpus.octopus_reflexes.runner import OctopusReflexRunner

        reflex_runner = OctopusReflexRunner(root, ledger_path=target_ledger)
        if run_proof_check:
            proof_res = reflex_runner.run_pre_pr_proof(
                changed_files=list(paths),
                diff_text=diff_text,
                execution_id=exec_id,
            )
            ledger_events.extend(proof_res.ledger_events)
            if not proof_res.passed:
                blocked = True
                for failure in proof_res.failures:
                    reason = f"[PROOF] {failure}"
                    if reason not in block_reasons:
                        block_reasons.append(reason)
        if capture_failure and (blocked or failure_source):
            immune_res = reflex_runner.run_failure_immune(
                failure_source=failure_source or "fast_edit_reflex",
                command=command,
                exit_code=1 if blocked else 0,
                stderr="\n".join(block_reasons),
                changed_files=list(paths),
                execution_id=exec_id,
            )
            ledger_events.extend(immune_res.ledger_events)
            if immune_res.root_cause_summary:
                advisories.append(f"immune_reflex: {immune_res.root_cause_summary}")

    return FastReflexResult(
        passed=not blocked,
        blocked=blocked,
        elapsed_ms=round((time.perf_counter() - t_total) * 1000.0, 3),
        oss_shield=oss_report,
        elegance_gate=elegance_report,
        anti_sandbag=sandbag_report,
        advisories=advisories,
        block_reasons=block_reasons,
        ledger_events=ledger_events,
        ledger_warnings=ledger_warnings,
    )
