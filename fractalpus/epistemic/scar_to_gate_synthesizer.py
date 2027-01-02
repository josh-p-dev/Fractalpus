"""Automated Scar-to-Gate Proposal Synthesizer (Gates Over Reminders).

Pure Python 3.10+ stdlib organ that clusters recurring operational scars into
canonical failure families, computes a deterministic compounding ROI score for
each family, and synthesizes structured CI gate / regression-test proposals.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.merkle_provenance.native_digest_bridge import digest_text
from fractalpus.rsi.native_scar_cluster_bridge import cluster_scars
from fractalpus.rsi.scar_dedup_bridge import dedup_scars

SCHEMA_VERSION = "1.0"

SEVERITY_WEIGHTS: dict[str, float] = {
    "low": 1.0,
    "medium": 2.0,
    "high": 3.5,
    "critical": 5.0,
}

_SEVERITY_ALIASES: dict[str, str] = {
    "p0": "critical",
    "crit": "critical",
    "critical": "critical",
    "sev0": "critical",
    "sev1": "critical",
    "p1": "high",
    "high": "high",
    "error": "high",
    "sev2": "high",
    "p2": "medium",
    "med": "medium",
    "medium": "medium",
    "warn": "medium",
    "warning": "medium",
    "sev3": "medium",
    "p3": "low",
    "low": "low",
    "info": "low",
}

_BRACKET_ID_RE = re.compile(r"^\s*[-*]?\s*\[([^\]]+)\]\s*(.*)$")
_PATH_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.(?:py|json|jsonl|yml|yaml|toml|md|rs|ts|js)\b"
)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_FALLBACK_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "into",
        "when",
        "must",
        "should",
        "stop",
        "scar",
        "error",
        "fail",
        "failed",
        "failure",
    }
)


@dataclass(frozen=True)
class FailureFamilySpec:
    """Declarative specification for clustering a recurring failure family."""

    family_id: str
    label: str
    patterns: tuple[str, ...]
    default_severity: str
    prevention_leverage: float
    target_invariant: str
    proposed_gate_path: str
    test_template: str


DEFAULT_FAILURE_FAMILIES: tuple[FailureFamilySpec, ...] = (
    FailureFamilySpec(
        family_id="path_isolation_leak",
        label="Path-Isolation & Public-Hygiene Leak",
        patterns=(
            r"path[-_\s]+isolation",
            r"path[-_\s]+traversal",
            r"outside\s+repository",
            r"worktree\s+escape",
            r"host[-_\s]+local\s+path",
            r"username\s+leak",
            r"bucket[-_\s]?a\s+(?:hygiene|leak)",
            r"[a-z]:\\users\\",
            r"/users/[a-z0-9_.-]+/",
        ),
        default_severity="critical",
        prevention_leverage=1.5,
        target_invariant=(
            "All repository-scoped paths must resolve strictly inside the repo root, "
            "and tracked files must contain zero host-local paths or usernames."
        ),
        proposed_gate_path="scripts/check_public_hygiene.py",
        test_template=(
            "def test_gate_path_isolation_rejects_escape(tmp_path):\n"
            "    # Feed traversal and symlink/junction escape paths to the CLI/path guard\n"
            "    # and assert fail-closed rejection (exit code 2 or ValueError).\n"
            "    assert not outside_path.is_relative_to(repo_root)\n"
        ),
    ),
    FailureFamilySpec(
        family_id="console_window_leak",
        label="Windows Console-Window Leak",
        patterns=(
            r"console[-_\s]+window",
            r"create_no_window",
            r"window\s+flash",
            r"no[-_\s]+window\s+gate",
            r"popup\s+(?:cmd|console|powershell)",
            r"subprocess.*creationflags",
        ),
        default_severity="high",
        prevention_leverage=1.4,
        target_invariant=(
            "Every Windows subprocess spawn must pass CREATE_NO_WINDOW or route through "
            "fractalpus.win_proc to eliminate console-window flashes."
        ),
        proposed_gate_path="scripts/windows_no_window_gate.py",
        test_template=(
            "def test_gate_no_console_window_leak(tmp_path):\n"
            "    # Scan target modules with windows_no_window_gate and assert 0 unguarded\n"
            "    # subprocess.run / Popen calls lacking CREATE_NO_WINDOW.\n"
            "    assert violations == []\n"
        ),
    ),
    FailureFamilySpec(
        family_id="bom_parse_error",
        label="UTF-8 BOM / Line-Ending Parse Error",
        patterns=(
            r"\bbom\b",
            r"byte\s+order\s+mark",
            r"\\ufeff",
            r"utf-?8[-_]?sig",
            r"crlf\s+(?:drift|leak|parse)",
        ),
        default_severity="high",
        prevention_leverage=1.35,
        target_invariant=(
            "Tracked source and config files must be BOM-less UTF-8 with LF line endings, "
            "and JSON/JSONL readers must tolerate UTF-8-SIG inputs without crashing."
        ),
        proposed_gate_path="scripts/check_bom_and_line_endings.py",
        test_template=(
            "def test_gate_bom_parse_resilience(tmp_path):\n"
            "    sample = tmp_path / 'scars.json'\n"
            "    sample.write_bytes(b'\\xef\\xbb\\xbf[]')\n"
            "    assert load_json_tolerant(sample) == []\n"
        ),
    ),
    FailureFamilySpec(
        family_id="stale_lock_contention",
        label="Stale Lock Contention & Lease Expiry",
        patterns=(
            r"stale\s+lock",
            r"lock\s+contention",
            r"lock\s+timeout",
            r"lockfile",
            r"deadlock",
            r"orphaned\s+lock",
        ),
        default_severity="high",
        prevention_leverage=1.3,
        target_invariant=(
            "File and bus locks must carry PID and timestamp leases with automatic "
            "stale-lock reclamation and bounded contention recovery."
        ),
        proposed_gate_path="scripts/check_lock_lease_hygiene.py",
        test_template=(
            "def test_gate_stale_lock_reclaimed(tmp_path):\n"
            "    # Write an expired lock with a dead PID and verify acquisition reclaims it\n"
            "    # cleanly without hanging or failing.\n"
            "    assert acquire_lock_with_lease(lock_path, stale_after_s=1.0)\n"
        ),
    ),
    FailureFamilySpec(
        family_id="organ_wiring_shelfware",
        label="Unwired Organ / CLI Shelfware",
        patterns=(
            r"organ[-_\s]+wiring",
            r"shelfware",
            r"unwired\s+(?:organ|module)",
            r"dead\s+wiring",
            r"orphan\s+module",
        ),
        default_severity="high",
        prevention_leverage=1.35,
        target_invariant=(
            "Every non-exempt module under fractalpus/ must be statically reachable from "
            "a live non-test entrypoint with real downstream consumption."
        ),
        proposed_gate_path="scripts/check_organ_wiring.py",
        test_template=(
            "def test_gate_organ_live_entrypoint_wired():\n"
            "    # Invoke the live CLI/runtime entrypoint and assert real behavioral output\n"
            "    # rather than import-only wiring.\n"
            "    assert exit_code == 0\n"
        ),
    ),
    FailureFamilySpec(
        family_id="cement_test_autophagy",
        label="Cement Test Churn & TDD Theater",
        patterns=(
            r"cement\s+test",
            r"tdd[-_\s]+theater",
            r"mock[-_\s]+tautolog",
            r"autophagy",
            r"internal\s+refactor",
        ),
        default_severity="medium",
        prevention_leverage=1.25,
        target_invariant=(
            "Tests must assert public behavioral contracts rather than pinning internal "
            "registry snapshots or mock-tautologies."
        ),
        proposed_gate_path="scripts/anti_theater_guard.py",
        test_template=(
            "def test_gate_anti_cement_behavioral_contract():\n"
            "    # Run anti_theater_guard --strict on modified tests and assert 0 cement\n"
            "    # registry-equality or mock-tautology findings.\n"
            "    assert guard_exit_code == 0\n"
        ),
    ),
    FailureFamilySpec(
        family_id="ssot_literal_drift",
        label="SSOT Literal & Constant Drift",
        patterns=(
            r"ssot\s+literal",
            r"duplicate\s+literal",
            r"semver.*drift",
            r"version\s+drift",
            r"hardcoded\s+literal",
        ),
        default_severity="medium",
        prevention_leverage=1.2,
        target_invariant=(
            "Version strings and policy constants must be imported dynamically from a "
            "single source of truth rather than duplicated across modules."
        ),
        proposed_gate_path="scripts/check_ssot_literals.py",
        test_template=(
            "def test_gate_ssot_literal_imported():\n"
            "    # Verify consumer modules reference the canonical constant rather than\n"
            "    # duplicating raw version or policy literals.\n"
            "    assert duplicate_literal_hits == []\n"
        ),
    ),
    FailureFamilySpec(
        family_id="invented_concurrency_cap",
        label="Invented Concurrency Cap",
        patterns=(
            r"invented[-_\s]+cap",
            r"hard_cap_",
            r"max_workers",
            r"max_tabs",
            r"clamp_.*concurrency",
        ),
        default_severity="medium",
        prevention_leverage=1.2,
        target_invariant=(
            "Concurrency must be governed by real RAM/CPU/latency/429 backpressure "
            "rather than arbitrary static slot caps."
        ),
        proposed_gate_path="scripts/anti_theater_guard.py",
        test_template=(
            "def test_gate_zero_invented_caps():\n"
            "    # Assert anti_theater_guard reports zero INVENTED_CAP violations.\n"
            "    assert invented_cap_hits == []\n"
        ),
    ),
)


@dataclass(frozen=True)
class ScarRecord:
    """Normalized representation of a single operational scar."""

    scar_id: str
    text: str
    category: str = ""
    severity: str = ""
    target_path: str = ""
    hit_count: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "scar_id": self.scar_id,
            "text": self.text,
            "category": self.category,
            "severity": self.severity,
            "target_path": self.target_path,
            "hit_count": self.hit_count,
        }


@dataclass(frozen=True)
class GateProposal:
    """Concrete 'Gates Over Reminders' CI gate and test proposal."""

    family_id: str
    family_label: str
    hit_count: int
    severity: str
    roi_score: float
    target_invariant: str
    proposed_gate_path: str
    proposed_test_case: str
    source_scar_ids: tuple[str, ...]
    affected_targets: tuple[str, ...] = ()
    sample_evidence: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "family_id": self.family_id,
            "family_label": self.family_label,
            "hit_count": self.hit_count,
            "severity": self.severity,
            "roi_score": self.roi_score,
            "target_invariant": self.target_invariant,
            "proposed_gate_path": self.proposed_gate_path,
            "proposed_test_case": self.proposed_test_case,
            "source_scar_ids": list(self.source_scar_ids),
            "affected_targets": list(self.affected_targets),
            "sample_evidence": list(self.sample_evidence),
        }


@dataclass(frozen=True)
class ScarToGateReport:
    """Ranked collection of synthesized gate proposals."""

    schema_version: str
    total_scars_ingested: int
    total_hits: int
    min_hits: int
    proposals: tuple[GateProposal, ...]
    unpromoted_families: tuple[str, ...] = ()
    s0_receipts: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "total_scars_ingested": self.total_scars_ingested,
            "total_hits": self.total_hits,
            "min_hits": self.min_hits,
            "proposal_count": len(self.proposals),
            "proposals": [p.to_dict() for p in self.proposals],
            "unpromoted_families": list(self.unpromoted_families),
        }
        if self.s0_receipts:
            payload["s0_receipts"] = dict(self.s0_receipts)
        return payload

    def to_markdown(self) -> str:
        lines = [
            "# Automated Scar-to-Gate Proposal Report",
            "",
            (
                f"- Scars ingested: **{self.total_scars_ingested}** "
                f"(total hits: **{self.total_hits}**, min_hits: **{self.min_hits}**)"
            ),
            f"- Synthesized gate proposals: **{len(self.proposals)}**",
            "",
        ]
        if not self.proposals:
            lines.append("_No failure families met the promotion threshold._")
            return "\n".join(lines)

        lines.extend(
            [
                "| Rank | Family | Hits | Severity | ROI Score | Proposed Gate |",
                "|---:|---|---:|---|---:|---|",
            ]
        )
        for rank, prop in enumerate(self.proposals, start=1):
            lines.append(
                f"| {rank} | `{prop.family_id}` | {prop.hit_count} | "
                f"{prop.severity} | {prop.roi_score:.4f} | `{prop.proposed_gate_path}` |"
            )

        for rank, prop in enumerate(self.proposals, start=1):
            lines.extend(
                [
                    "",
                    f"## {rank}. {prop.family_label} (`{prop.family_id}`)",
                    f"- **Target Invariant:** {prop.target_invariant}",
                    f"- **Proposed Gate Path:** `{prop.proposed_gate_path}`",
                    f"- **Compounding ROI:** `{prop.roi_score:.4f}` (hits={prop.hit_count}, severity={prop.severity})",
                    f"- **Source Scars:** {', '.join(f'`{sid}`' for sid in prop.source_scar_ids)}",
                ]
            )
            if prop.affected_targets:
                lines.append(
                    f"- **Affected Targets:** {', '.join(f'`{t}`' for t in prop.affected_targets)}"
                )
            lines.extend(
                [
                    "",
                    "```python",
                    prop.proposed_test_case.rstrip("\n"),
                    "```",
                ]
            )
        return "\n".join(lines)


def _normalize_severity(raw: str | None) -> str:
    if not raw:
        return ""
    cleaned = str(raw).strip().lower()
    return _SEVERITY_ALIASES.get(cleaned, "")


def _slugify(raw: str) -> str:
    slug = _NON_ALNUM_RE.sub("_", raw.strip().lower()).strip("_")
    return slug or "uncategorized"


def _deterministic_scar_id(text: str, index: int) -> str:
    digest = hashlib.sha256(f"{index}:{text}".encode()).hexdigest()[:12]
    return f"scar-{digest}"


def _extract_target_path(text: str) -> str:
    match = _PATH_TOKEN_RE.search(text)
    return match.group(0) if match else ""


def normalize_scar(item: Any, *, index: int = 0) -> ScarRecord:
    """Coerce a ScarRecord, mapping, or raw string into a canonical ScarRecord."""
    if isinstance(item, ScarRecord):
        return item

    if isinstance(item, str):
        raw_text = item.strip()
        scar_id = ""
        body = raw_text
        bracket_match = _BRACKET_ID_RE.match(raw_text)
        if bracket_match:
            scar_id = bracket_match.group(1).strip()
            body = bracket_match.group(2).strip() or raw_text
        if not scar_id:
            scar_id = _deterministic_scar_id(body, index)
        return ScarRecord(
            scar_id=scar_id,
            text=body,
            category="",
            severity="",
            target_path=_extract_target_path(body),
            hit_count=1,
        )

    if isinstance(item, Mapping):
        text_parts = [
            str(item.get(k)).strip()
            for k in ("title", "summary", "message", "description", "rule", "text")
            if item.get(k) not in (None, "")
        ]
        # Preserve order while deduplicating identical text fragments.
        deduped_parts = list(dict.fromkeys(text_parts))
        text = " — ".join(deduped_parts) if deduped_parts else json.dumps(dict(item), sort_keys=True)

        raw_id = item.get("scar_id") or item.get("id")
        scar_id = str(raw_id).strip() if raw_id not in (None, "") else _deterministic_scar_id(text, index)

        raw_cat = item.get("family_id") or item.get("family") or item.get("category") or item.get("kind") or ""
        category = str(raw_cat).strip()

        raw_sev = item.get("severity") or item.get("priority") or item.get("level") or ""
        severity = _normalize_severity(str(raw_sev))

        raw_target = item.get("target_path") or item.get("target") or item.get("file") or item.get("path") or ""
        target_path = str(raw_target).strip() or _extract_target_path(text)

        raw_hits = item.get("hit_count", item.get("count", item.get("occurrences", 1)))
        try:
            hit_count = int(raw_hits)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid hit_count {raw_hits!r} for scar {scar_id!r}") from exc
        if hit_count < 1:
            raise ValueError(f"hit_count must be >= 1, got {hit_count} for scar {scar_id!r}")

        return ScarRecord(
            scar_id=scar_id,
            text=text,
            category=category,
            severity=severity,
            target_path=target_path,
            hit_count=hit_count,
        )

    raise TypeError(f"Unsupported scar record type: {type(item).__name__}")


def load_scars_from_path(path: Path) -> list[ScarRecord]:
    """Load scars from a JSON, JSONL, or plain-text file (UTF-8 / UTF-8-SIG tolerant)."""
    raw = path.read_text(encoding="utf-8-sig")
    stripped = raw.strip()
    if not stripped:
        return []

    if stripped.startswith(("[", "{")):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list):
            return [normalize_scar(item, index=i) for i, item in enumerate(parsed)]
        if isinstance(parsed, dict):
            if isinstance(parsed.get("scars"), list):
                return [normalize_scar(item, index=i) for i, item in enumerate(parsed["scars"])]
            if isinstance(parsed.get("items"), list):
                return [normalize_scar(item, index=i) for i, item in enumerate(parsed["items"])]
            return [normalize_scar(parsed, index=0)]

    records: list[ScarRecord] = []
    for idx, line in enumerate(raw.splitlines()):
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        if entry.startswith(("{", '"')):
            try:
                parsed_line = json.loads(entry)
                records.append(normalize_scar(parsed_line, index=idx))
                continue
            except json.JSONDecodeError:
                pass
        records.append(normalize_scar(entry, index=idx))
    return records


def _fallback_family_spec(scar: ScarRecord) -> FailureFamilySpec:
    if scar.category:
        slug = _slugify(scar.category)
        family_id = slug
        label = f"Recurring {slug.replace('_', ' ').title()}"
    else:
        tokens = [
            tok
            for tok in _NON_ALNUM_RE.split(scar.text.lower())
            if len(tok) >= 3 and tok not in _FALLBACK_STOPWORDS and not tok.isdigit()
        ]
        sig_tokens = list(dict.fromkeys(tokens))[:3]
        slug = "_".join(sig_tokens) if sig_tokens else "uncategorized"
        family_id = f"fallback_{slug}"
        label = f"Recurring {slug.replace('_', ' ').title()}"

    return FailureFamilySpec(
        family_id=family_id,
        label=label,
        patterns=(),
        default_severity=scar.severity or "medium",
        prevention_leverage=1.1,
        target_invariant=(
            f"Prevent recurrence of failure family '{family_id}' via an automated CI gate "
            "and behavioral regression test."
        ),
        proposed_gate_path=f"scripts/gates/check_{family_id}.py",
        test_template=(
            f"def test_gate_{family_id}_regression():\n"
            f"    # Reproduce failure family '{family_id}' and assert the gate rejects it.\n"
            "    assert gate_report.passed is True\n"
        ),
    )


def classify_scar_family(
    scar: ScarRecord,
    *,
    extra_families: Sequence[FailureFamilySpec] | None = None,
) -> FailureFamilySpec:
    """Match a scar to a known failure family or synthesize a deterministic fallback family."""
    families: tuple[FailureFamilySpec, ...] = (
        tuple(extra_families) + DEFAULT_FAILURE_FAMILIES
        if extra_families
        else DEFAULT_FAILURE_FAMILIES
    )
    haystack = f"{scar.scar_id} {scar.category} {scar.text} {scar.target_path}".lower()

    if scar.category:
        cat_slug = _slugify(scar.category)
        for spec in families:
            if spec.family_id == cat_slug:
                return spec

    for spec in families:
        if any(re.search(pattern, haystack, flags=re.IGNORECASE) for pattern in spec.patterns):
            return spec

    return _fallback_family_spec(scar)


def compute_compounding_roi(
    *,
    hit_count: int,
    severity: str,
    prevention_leverage: float,
    unique_target_count: int = 0,
) -> float:
    """Compute a deterministic superlinear compounding ROI score for a failure family.

    Combines:
      - Superlinear recurrence pressure: ``hit_count * (1 + log2(hit_count))``
      - Severity multiplier: low=1.0, medium=2.0, high=3.5, critical=5.0
      - Family prevention leverage (typically 1.1..1.5)
      - Cross-file blast-radius breadth: ``1 + 0.25 * log1p(unique_target_count)``
    """
    if hit_count < 1:
        raise ValueError(f"hit_count must be >= 1, got {hit_count}")
    if prevention_leverage <= 0 or not math.isfinite(prevention_leverage):
        raise ValueError(f"prevention_leverage must be positive finite, got {prevention_leverage}")
    sev_key = _normalize_severity(severity) or "medium"
    sev_weight = SEVERITY_WEIGHTS[sev_key]
    recurrence_factor = hit_count * (1.0 + math.log2(hit_count))
    breadth_factor = 1.0 + 0.25 * math.log1p(max(0, unique_target_count))
    return round(recurrence_factor * sev_weight * prevention_leverage * breadth_factor, 4)


def _pick_highest_severity(scars: Sequence[ScarRecord], default_severity: str) -> str:
    best = _normalize_severity(default_severity) or "medium"
    best_weight = SEVERITY_WEIGHTS[best]
    for scar in scars:
        sev = _normalize_severity(scar.severity)
        if sev and SEVERITY_WEIGHTS[sev] > best_weight:
            best = sev
            best_weight = SEVERITY_WEIGHTS[sev]
    return best


def _render_test_case(spec: FailureFamilySpec, affected_targets: tuple[str, ...]) -> str:
    if not affected_targets:
        return spec.test_template
    target_comment = f"# Observed targets: {', '.join(affected_targets)}\n"
    return target_comment + spec.test_template


_CEMENT_TEST_ANTIPATTERN_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "hardcoded_line_count_pin",
        re.compile(
            r"(?i)\b(?:line_count|loc|max_lines|num_lines|len\s*\(\s*lines\s*\)|splitlines\s*\(\s*\)\s*\))\s*"
            r"(?:==|<=|>=|<|>)\s*\d+"
        ),
    ),
    (
        "python_version_string_pin",
        re.compile(
            r"(?i)(?:python_version|requires[-_]python|sys\.version)\s*(?:==|!=|in)\s*['\"][><=~!]*3\.\d+"
            r"|assert\s+['\"]3\.\d+['\"]\s+in\b"
        ),
    ),
    (
        "dunder_all_pin",
        re.compile(
            r"(?i)(?:__all__\s*==|set\s*\(\s*__all__\s*\)\s*==|len\s*\(\s*__all__\s*\)\s*(?:==|<=|>=|<|>)\s*\d+)"
        ),
    ),
    (
        "skill_or_registry_count_pin",
        re.compile(
            r"(?i)(?:len\s*\(\s*(?:skills|commands|tools|families|default_failure_families)\s*\)\s*"
            r"(?:==|<=|>=|<|>)\s*\d+|(?:skill_count|command_count|tool_count)\s*(?:==|<=|>=|<|>)\s*\d+)"
        ),
    ),
    (
        "ci_workflow_filename_pin",
        re.compile(r"(?i)assert\s+['\"][^'\"]*ci\.yml['\"]\s+in\b"),
    ),
)


def detect_cement_test_antipatterns(text: str) -> tuple[str, ...]:
    """Return sorted rule IDs for brittle cement-test antipatterns found in ``text``."""
    haystack = str(text or "")
    matched = [
        rule_id
        for rule_id, pattern in _CEMENT_TEST_ANTIPATTERN_RULES
        if pattern.search(haystack)
    ]
    return tuple(sorted(set(matched)))


def synthesize_scar_to_gate_proposals(
    scars: Iterable[Any],
    *,
    min_hits: int = 1,
    extra_families: Sequence[FailureFamilySpec] | None = None,
    reject_cement_antipatterns: bool = False,
) -> ScarToGateReport:
    """Cluster scars by failure family and emit ROI-ranked GateProposals."""
    if min_hits < 1:
        raise ValueError(f"min_hits must be >= 1, got {min_hits}")

    normalized: list[ScarRecord] = [
        normalize_scar(item, index=i) for i, item in enumerate(scars)
    ]

    dedup_input = [
        {
            "file": s.target_path,
            "symbol": s.category or s.scar_id,
            "error_signature": s.text,
            "mast_category": s.severity,
        }
        for s in normalized
    ]
    cluster_input = [
        {
            "id": s.scar_id,
            "text": s.text,
            "file": s.target_path,
            "error_signature": s.text,
        }
        for s in normalized
    ]
    dedup_resp = dedup_scars(dedup_input) if dedup_input else None
    cluster_resp = cluster_scars(cluster_input) if cluster_input else None
    t0_ns = time.perf_counter_ns()
    digest_resp = digest_text(json.dumps(dedup_input, sort_keys=True, separators=(",", ":")))
    digest_elapsed_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)
    digest_native = bool(digest_resp.get("used_native", False))
    s0_receipts: dict[str, Any] = {
        "dedup": (
            {
                "backend": dedup_resp.get("backend", "python_fallback"),
                "used_native": bool(dedup_resp.get("used_native", False)),
                "fallback_reason": dedup_resp.get("fallback_reason"),
                "elapsed_ms": dedup_resp.get("elapsed_ms", 0.0),
                "total": dedup_resp.get("total", 0),
                "duplicate_count": dedup_resp.get("duplicate_count", 0),
            }
            if dedup_resp is not None
            else None
        ),
        "cluster": (
            {
                "backend": cluster_resp.get("backend", "python_fallback"),
                "used_native": bool(cluster_resp.get("used_native", False)),
                "fallback_reason": cluster_resp.get("fallback_reason"),
                "elapsed_ms": cluster_resp.get("elapsed_ms", 0.0),
                "cluster_count": cluster_resp.get("cluster_count", 0),
                "noise_filtered": cluster_resp.get("noise_filtered", 0),
            }
            if cluster_resp is not None
            else None
        ),
        "digest": {
            "backend": str(digest_resp.get("backend") or ("native_blood_s0" if digest_native else "python_fallback")),
            "used_native": digest_native,
            "fallback_reason": None if digest_native else str(digest_resp.get("fallback_reason") or "native_unavailable"),
            "elapsed_ms": digest_elapsed_ms,
        },
    }

    clusters: dict[str, list[ScarRecord]] = {}
    specs_by_family: dict[str, FailureFamilySpec] = {}
    for scar in normalized:
        spec = classify_scar_family(scar, extra_families=extra_families)
        specs_by_family.setdefault(spec.family_id, spec)
        clusters.setdefault(spec.family_id, []).append(scar)

    proposals: list[GateProposal] = []
    unpromoted: list[str] = []
    rejected_cement: list[dict[str, Any]] = []

    for family_id, members in clusters.items():
        spec = specs_by_family[family_id]
        hit_count = sum(m.hit_count for m in members)
        if hit_count < min_hits:
            unpromoted.append(family_id)
            continue

        severity = _pick_highest_severity(members, spec.default_severity)
        source_ids = tuple(dict.fromkeys(m.scar_id for m in members))
        targets = tuple(sorted({m.target_path for m in members if m.target_path}))
        evidence = tuple(dict.fromkeys(m.text for m in members))[:3]
        rendered_test = _render_test_case(spec, targets)
        if reject_cement_antipatterns:
            antipatterns = detect_cement_test_antipatterns(f"{spec.target_invariant}\n{rendered_test}")
            if antipatterns:
                rejected_cement.append(
                    {
                        "family_id": spec.family_id,
                        "reasons": list(antipatterns),
                        "source_scar_ids": list(source_ids),
                    }
                )
                continue
        roi = compute_compounding_roi(
            hit_count=hit_count,
            severity=severity,
            prevention_leverage=spec.prevention_leverage,
            unique_target_count=len(targets),
        )
        proposals.append(
            GateProposal(
                family_id=spec.family_id,
                family_label=spec.label,
                hit_count=hit_count,
                severity=severity,
                roi_score=roi,
                target_invariant=spec.target_invariant,
                proposed_gate_path=spec.proposed_gate_path,
                proposed_test_case=rendered_test,
                source_scar_ids=source_ids,
                affected_targets=targets,
                sample_evidence=evidence,
            )
        )

    proposals.sort(key=lambda p: (-p.roi_score, -p.hit_count, p.family_id))
    unpromoted.sort()
    if rejected_cement:
        rejected_cement.sort(key=lambda item: str(item["family_id"]))
        s0_receipts["rejected_cement_proposals"] = rejected_cement

    return ScarToGateReport(
        schema_version=SCHEMA_VERSION,
        total_scars_ingested=len(normalized),
        total_hits=sum(s.hit_count for s in normalized),
        min_hits=min_hits,
        proposals=tuple(proposals),
        unpromoted_families=tuple(unpromoted),
        s0_receipts=s0_receipts,
    )


def synthesize_ci_failure_gate_proposals(
    ci_digest: Any,
    *,
    min_hits: int = 1,
    extra_families: Sequence[FailureFamilySpec] | None = None,
    reject_cement_antipatterns: bool = True,
) -> ScarToGateReport:
    """Ingest a GitHub Actions CI failure digest and synthesize behavioral GateProposals.

    Normalizes the digest via ``gh_actions_bridge.build_ci_failure_scar_records`` so
    secrets, tokens, and machine-local host paths are redacted before synthesis, and
    filters out brittle cement-test antipatterns by default.
    """
    from fractalpus.bridges.gh_actions_bridge import build_ci_failure_scar_records

    scar_dicts = build_ci_failure_scar_records(ci_digest)
    report = synthesize_scar_to_gate_proposals(
        scar_dicts,
        min_hits=min_hits,
        extra_families=extra_families,
        reject_cement_antipatterns=reject_cement_antipatterns,
    )
    rejected_count = len(report.s0_receipts.get("rejected_cement_proposals", ()))
    receipts = dict(report.s0_receipts)
    receipts["ci_bridge"] = {
        "scars_normalized": len(scar_dicts),
        "rejected_cement_count": rejected_count,
    }
    return ScarToGateReport(
        schema_version=report.schema_version,
        total_scars_ingested=report.total_scars_ingested,
        total_hits=report.total_hits,
        min_hits=report.min_hits,
        proposals=report.proposals,
        unpromoted_families=report.unpromoted_families,
        s0_receipts=receipts,
    )


PREFLIGHT_MIN_CLUSTER_HITS = 3
PREFLIGHT_DEFAULT_EXPIRY_DAYS = 30


@dataclass(frozen=True)
class PreflightS0Rule:
    """Hot-loadable S0 preflight rule synthesized from recurring failure scars."""

    rule_id: str
    signature: str
    pattern: str
    reason: str
    expiry_utc: str
    created_at_utc: str
    severity: str = "high"
    hit_count: int = 0
    source_scar_ids: tuple[str, ...] = ()
    false_positives: int = 0
    clean_corpus_size: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "signature": self.signature,
            "pattern": self.pattern,
            "reason": self.reason,
            "expiry_utc": self.expiry_utc,
            "created_at_utc": self.created_at_utc,
            "severity": self.severity,
            "hit_count": int(self.hit_count),
            "source_scar_ids": list(self.source_scar_ids),
            "false_positives": int(self.false_positives),
            "clean_corpus_size": int(self.clean_corpus_size),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PreflightS0Rule:
        return cls(
            rule_id=str(data.get("rule_id") or ""),
            signature=str(data.get("signature") or ""),
            pattern=str(data.get("pattern") or ""),
            reason=str(data.get("reason") or ""),
            expiry_utc=str(data.get("expiry_utc") or ""),
            created_at_utc=str(data.get("created_at_utc") or ""),
            severity=str(data.get("severity") or "high"),
            hit_count=int(data.get("hit_count", 0)),
            source_scar_ids=tuple(str(x) for x in data.get("source_scar_ids", ()) if str(x)),
            false_positives=int(data.get("false_positives", 0)),
            clean_corpus_size=int(data.get("clean_corpus_size", 0)),
        )


def _coerce_utc(now_utc: datetime | str | None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if isinstance(now_utc, datetime):
        return now_utc.astimezone(timezone.utc) if now_utc.tzinfo else now_utc.replace(tzinfo=timezone.utc)
    raw = str(now_utc).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    parsed = datetime.fromisoformat(raw)
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def synthesize_preflight_s0_rule_table(
    scars: Iterable[Any],
    *,
    clean_corpus: Sequence[str] = (),
    min_cluster_hits: int = PREFLIGHT_MIN_CLUSTER_HITS,
    expiry_days: int = PREFLIGHT_DEFAULT_EXPIRY_DAYS,
    now_utc: datetime | str | None = None,
    output_path: Path | str | None = None,
) -> dict[str, Any]:
    """Cluster >=min_cluster_hits identical scars into a hot-loadable S0 preflight rule table.

    Every candidate rule carries explicit Reason+Expiry metadata and is replayed
    against ``clean_corpus`` before emission; rules with any false positive are
    rejected and recorded in ``rejected_rules``.
    """
    if min_cluster_hits < 1:
        raise ValueError(f"min_cluster_hits must be >= 1, got {min_cluster_hits}")
    if expiry_days < 1:
        raise ValueError(f"expiry_days must be >= 1, got {expiry_days}")

    now_dt = _coerce_utc(now_utc)
    created_iso = _format_utc(now_dt)
    expiry_iso = _format_utc(now_dt + timedelta(days=expiry_days))

    normalized = [normalize_scar(item, index=i) for i, item in enumerate(scars)]
    clusters: dict[str, list[ScarRecord]] = {}
    for scar in normalized:
        sig = " ".join(scar.text.strip().split())
        if not sig:
            continue
        clusters.setdefault(sig, []).append(scar)

    corpus = [str(cmd) for cmd in clean_corpus]
    rules: list[dict[str, Any]] = []
    rejected_rules: list[dict[str, Any]] = []

    for sig in sorted(clusters):
        members = clusters[sig]
        hit_count = sum(m.hit_count for m in members)
        if hit_count < min_cluster_hits:
            continue

        rule_hash = hashlib.sha256(sig.encode("utf-8")).hexdigest()[:12]
        rule_id = f"s0-preflight-{rule_hash}"
        severity = _pick_highest_severity(members, "high")
        source_ids = tuple(dict.fromkeys(m.scar_id for m in members))
        false_positives = sum(1 for cmd in corpus if sig in cmd)
        reason = (
            f"Auto-synthesized S0 preflight rule from {hit_count} identical verified failure scars "
            f"(cluster={rule_id})."
        )

        if false_positives > 0:
            rejected_rules.append(
                {
                    "rule_id": rule_id,
                    "signature": sig,
                    "pattern": sig,
                    "hit_count": hit_count,
                    "false_positives": false_positives,
                    "rejection_reason": "clean_corpus_false_positive",
                }
            )
            continue

        rule = PreflightS0Rule(
            rule_id=rule_id,
            signature=sig,
            pattern=sig,
            reason=reason,
            expiry_utc=expiry_iso,
            created_at_utc=created_iso,
            severity=severity,
            hit_count=hit_count,
            source_scar_ids=source_ids,
            false_positives=0,
            clean_corpus_size=len(corpus),
        )
        rules.append(rule.to_dict())

    table: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "engine": "scar_cluster_s0",
        "generated_at_utc": created_iso,
        "min_cluster_hits": int(min_cluster_hits),
        "clean_corpus_size": len(corpus),
        "rules": rules,
        "rejected_rules": rejected_rules,
    }

    if output_path is not None:
        out_path = Path(output_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(table, indent=2) + "\n", encoding="utf-8")

    return table


_PREFLIGHT_TABLE_CACHE: dict[str, tuple[int, int, Mapping[str, Any]]] = {}


def _load_preflight_table_cached(path_like: Path | str) -> Mapping[str, Any]:
    path = Path(path_like)
    key = str(path.resolve())
    st = path.stat()
    cached = _PREFLIGHT_TABLE_CACHE.get(key)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    loaded = json.loads(path.read_text(encoding="utf-8-sig"))
    _PREFLIGHT_TABLE_CACHE[key] = (st.st_mtime_ns, st.st_size, loaded)
    return loaded


def evaluate_preflight_s0_rule_table(
    table_or_path: Mapping[str, Any] | Path | str,
    command: str,
    *,
    now_utc: datetime | str | None = None,
) -> dict[str, Any]:
    """Evaluate a command against a hot-loadable S0 preflight rule table in <5ms."""
    if isinstance(table_or_path, (Path, str)):
        table = _load_preflight_table_cached(table_or_path)
    else:
        table = table_or_path

    t0 = time.perf_counter_ns()
    now_iso = _format_utc(_coerce_utc(now_utc))
    matched_ids: list[str] = []
    reason = ""
    cmd_text = str(command)

    for raw_rule in table.get("rules", ()):
        pattern = str(raw_rule.get("pattern") or "")
        if not pattern:
            continue
        expiry = str(raw_rule.get("expiry_utc") or "")
        if expiry and expiry <= now_iso:
            continue
        if pattern in cmd_text:
            matched_ids.append(str(raw_rule.get("rule_id") or ""))
            if not reason:
                reason = str(raw_rule.get("reason") or "")

    elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
    return {
        "blocked": bool(matched_ids),
        "matched_rule_ids": matched_ids,
        "reason": reason,
        "elapsed_ms": round(elapsed_ms, 4),
    }


__all__ = [
    "DEFAULT_FAILURE_FAMILIES",
    "PREFLIGHT_DEFAULT_EXPIRY_DAYS",
    "PREFLIGHT_MIN_CLUSTER_HITS",
    "SCHEMA_VERSION",
    "SEVERITY_WEIGHTS",
    "FailureFamilySpec",
    "GateProposal",
    "PreflightS0Rule",
    "ScarRecord",
    "ScarToGateReport",
    "classify_scar_family",
    "compute_compounding_roi",
    "detect_cement_test_antipatterns",
    "evaluate_preflight_s0_rule_table",
    "load_scars_from_path",
    "normalize_scar",
    "synthesize_ci_failure_gate_proposals",
    "synthesize_preflight_s0_rule_table",
    "synthesize_scar_to_gate_proposals",
]
