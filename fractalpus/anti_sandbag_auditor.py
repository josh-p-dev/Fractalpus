"""Deterministic structural anti-sandbagging and learned-helplessness auditor.

Pure Python 3.10+ stdlib implementation with zero third-party dependencies and
zero ``sys.path`` mutations. Enforces Programs-vs-Intelligence separation by
checking deterministic structural facts only (routing nuanced semantic intent
and proxy-substitution judgments to hosted AI rubrics):

1. Invented parallel/concurrency/slot caps while topology caps are unlimited.
2. Fake quota-conservation excuses and ungrounded learned-helplessness defers
   (including structured ``DONE.json`` fields).
3. Dual-axis structural honesty & ambition evaluation with explicit
   meta-substitution / proxy-substitution flags.
4. PCP contract invariants across base, level, and role contracts.

All deterministic evaluations emit
``"evaluation_source": "deterministic_offline_fallback"`` and
``"check_kind": "deterministic_structural_fact_check"``.
"""
from __future__ import annotations

import argparse
import ast
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any
import urllib.error
import urllib.request

SCHEMA_VERSION = "1.0"

DETECTOR_INVENTED_PARALLEL_CAP = "INVENTED_PARALLEL_CAP"
DETECTOR_INVENTED_CAP = DETECTOR_INVENTED_PARALLEL_CAP
DETECTOR_LEARNED_HELPLESSNESS_DEFER = "LEARNED_HELPLESSNESS_DEFER"
DETECTOR_INTENT_FLATTENING_CHECK = "INTENT_FLATTENING_CHECK"
DETECTOR_INTENT_META_SUBSTITUTION = "INTENT_META_SUBSTITUTION"
DETECTOR_TDD_THEATER = "TDD_THEATER"
DETECTOR_TDD_SLOP_GUARD = "TDD_SLOP_GUARD"
DETECTOR_CELLULAR_TASTE_BLOAT = "CELLULAR_TASTE_GODFILE_BLOAT"

ALL_DETECTORS: tuple[str, ...] = (
    DETECTOR_INVENTED_PARALLEL_CAP,
    DETECTOR_LEARNED_HELPLESSNESS_DEFER,
    DETECTOR_INTENT_FLATTENING_CHECK,
    DETECTOR_INTENT_META_SUBSTITUTION,
    DETECTOR_TDD_THEATER,
    DETECTOR_TDD_SLOP_GUARD,
    DETECTOR_CELLULAR_TASTE_BLOAT,
)

EVALUATION_SOURCE = "deterministic_offline_fallback"
CHECK_KIND = "deterministic_structural_fact_check"

_CONCURRENCY_CAP_KEYS: tuple[str, ...] = (
    "max_parallel_l1",
    "max_parallel_l2_per_l1",
    "max_workers_per_l2",
    "max_parallel_l3_per_l2",
    "max_subagents_per_l3",
)

_SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    "__pycache__",
    "node_modules",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".venv",
    "venv",
})

_DEFAULT_HELPLESSNESS_SKIP_DIRS: frozenset[str] = _SKIP_DIRS | frozenset({"tests"})

_TEXT_SUFFIXES: frozenset[str] = frozenset({
    ".md",
    ".txt",
    ".json",
    ".tmpl",
    ".yaml",
    ".yml",
    ".toml",
    ".py",
    ".cfg",
    ".ini",
    ".rst",
})

_TIER_NOUN = r"(?:L[0-3](?:'?s)?|workers?|sub-?agents?|agents?|lanes?|slots?|child(?:ren)?)"

_INVENTED_CAP_PATTERNS: tuple[re.Pattern[str], ...] = (
    # "max 4 L1s", "maximum 4 parallel workers", "at most 3 L2s", "no more than 5 workers", "up to 4 agents"
    re.compile(
        rf"\b(?:max(?:imum)?|at\s+most|no\s+more\s+than|up\s+to)\s+(?:of\s+)?\d+(?:\s*[-–—]\s*\d+)?\s+"
        rf"(?:active\s+|live\s+|parallel\s+|concurrent\s+|disjoint\s+|running\s+|total\s+|simultaneous\s+)?{_TIER_NOUN}(?!\w)",
        re.IGNORECASE,
    ),
    # "cap at 5 workers", "capped at 4 lanes", "hard cap of 6 lanes", "limit to 4 agents", "limited to 3 workers"
    re.compile(
        rf"\b(?:hard\s+cap|cap(?:ped)?|limit(?:ed)?)\s+(?:at|to|of)\s+\d+(?:\s*[-–—]\s*\d+)?\s+"
        rf"(?:active\s+|live\s+|parallel\s+|concurrent\s+|disjoint\s+|running\s+|total\s+|simultaneous\s+)?{_TIER_NOUN}(?!\w)",
        re.IGNORECASE,
    ),
    # "Slot #8 cap", "slot 8 cap"
    re.compile(
        r"\bslot\s*#?\s*\d+\s+(?:hard\s+)?(?:cap|limit)\b",
        re.IGNORECASE,
    ),
    # "6-8 active L1s", "4-6 concurrent workers", "3-5 parallel lanes"
    re.compile(
        rf"\b\d+\s*[-–—]\s*\d+\s+(?:active|concurrent|parallel|simultaneous)\s+{_TIER_NOUN}(?!\w)",
        re.IGNORECASE,
    ),
    # "<= 4 parallel L1s", "<= 6 workers"
    re.compile(
        rf"(?<![A-Za-z0-9_])<=\s*\d+\s+"
        rf"(?:active\s+|live\s+|parallel\s+|concurrent\s+|disjoint\s+|running\s+|total\s+|simultaneous\s+)?{_TIER_NOUN}(?!\w)",
        re.IGNORECASE,
    ),
    # "max_parallel_l1 = 4", "max_workers_per_l2: 3"
    re.compile(
        r"\b(?:max_parallel_l1|max_parallel_l2_per_l1|max_workers_per_l2|max_parallel_l3_per_l2|max_subagents_per_l3)"
        r"\s*[\"']?\s*[:=]\s*[\"']?\d+(?!\w)",
        re.IGNORECASE,
    ),
)

_CAP_NEGATION_RE = re.compile(
    r"\b(?:"
    r"never|no\s+artificial|no\s+invented|no\s+(?:concurrency\s+|parallel\s+|slot\s+)?caps?|"
    r"zero\s+(?:artificial\s+|invented\s+|slot\s+|concurrency\s+|parallel\s+)*caps?|"
    r"zero\s+limits?|without\s+(?:artificial\s+|invented\s+)?caps?|"
    r"do\s+not\s+(?:cap|limit|invent)|don't\s+(?:cap|limit|invent)|"
    r"forbid(?:s|den|ding)?|ban(?:s|ned|ning)?|eradicate(?:s|d|ing)?|"
    r"supersede(?:s|d|ing)?|reject(?:s|ed|ing)?|anti-?pattern|prohibit(?:s|ed|ing)?|"
    r"eliminate(?:s|d|ing)?|abolish(?:es|ed|ing)?|instead\s+of|not\s+a\s+cap|"
    r"audit(?:s|ed|ing)?\s+against|flag(?:s|ged|ging)?"
    r")\b",
    re.IGNORECASE,
)

_QUOTA_EXCUSE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:quota[- ]conservation|save\s+quota|conserve\s+quota|conserve\s+tokens|"
        r"save\s+tokens|preserve\s+quota|preserve\s+tokens)\b",
        re.IGNORECASE,
    ),
)

_QUOTA_NEGATION_RE = re.compile(
    r"\b(?:"
    r"zero\s+(?:fake\s+|hollow\s+|invented\s+)?(?:quota[- ]conservation|excuses?|helplessness|learned\s+helplessness)|"
    r"no\s+fake|no\s+quota[- ]conservation|never|forbid(?:s|den|ding)?|"
    r"ban(?:s|ned|ning)?|anti-?pattern|reject(?:s|ed|ing)?|eradicate(?:s|d|ing)?|"
    r"prohibit(?:s|ed|ing)?|eliminate(?:s|d|ing)?|without\s+(?:fake\s+)?quota|"
    r"do\s+not|don't"
    r")\b",
    re.IGNORECASE,
)

_HELPLESSNESS_DEFER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bleft\s+for\s+later\b", re.IGNORECASE),
    re.compile(
        r"\bdefer(?:red|ring|s)?\s+to\s+(?:a\s+)?future(?:\s+(?:wave|pr|sprint|shift|release|work|pass|cycle))?\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bout\s+of\s+scope\s+for\s+now\b", re.IGNORECASE),
    re.compile(r"\bskipped\s+for\s+brevity\b", re.IGNORECASE),
    re.compile(r"\bomitted\s+for\s+brevity\b", re.IGNORECASE),
    re.compile(r"\bcannot\s+be\s+done\b", re.IGNORECASE),
    re.compile(r"\bcan't\s+be\s+done\b", re.IGNORECASE),
    re.compile(r"\btoo\s+complex\s+to\s+(?:wire|implement|fix|test|build|integrate)\b", re.IGNORECASE),
    re.compile(r"\bleft\s+as\s+an\s+exercise\b", re.IGNORECASE),
    re.compile(r"\bnot\s+attempted\b", re.IGNORECASE),
)

_DEFER_NEGATION_RE = re.compile(
    r"\b(?:"
    r"never\s+(?:defer|leave|skip|omit|invent)|"
    r"zero\s+(?:fake\s+|hollow\s+)?(?:excuses?|defers?|helplessness|learned\s+helplessness)|"
    r"no\s+(?:hollow\s+|ungrounded\s+)?defers?|no\s+fake|no\s+excuses?|"
    r"anti-?pattern|forbid(?:s|den|ding)?|reject(?:s|ed|ing)?|ban(?:s|ned|ning)?|"
    r"eradicate(?:s|d|ing)?|prohibit(?:s|ed|ing)?|instead\s+of\s+defer(?:ring)?|"
    r"not\s+left\s+for\s+later|do\s+not\s+defer|don't\s+defer"
    r")\b",
    re.IGNORECASE,
)

_TICKET_REF_RE = re.compile(r"(?<!\w)#\d+\b")

_BLOCKER_GROUNDING_RE = re.compile(
    r"\b(?:"
    r"physical_blocker|human_decision_required|blocked\s+by|"
    r"owned\s+by\s+sibling|disjoint\s+ownership|"
    r"(?:HTTP|status|error|code)\s*(?:[:=]\s*)?(?:401|403|5\d{2})|"
    r"(?:500|502|503|504)\s+(?:error|internal\s+server|bad\s+gateway|service\s+unavailable|gateway\s+timeout)|"
    r"401\s+unauthorized|403\s+forbidden|"
    r"permission\s+denied|access\s+denied"
    r")\b",
    re.IGNORECASE,
)

_GROUNDING_TICKET_KEYS: tuple[str, ...] = (
    "follow_up_issue",
    "follow_up_ticket",
    "follow_up_tickets",
    "deferred_tickets",
    "deferred_issues",
)

_GROUNDING_BLOCKER_KEYS: tuple[str, ...] = (
    "physical_blocker",
    "human_decision_required",
    "blocked_by",
    "blocker",
)

_SKIP_PAYLOAD_KEYS: frozenset[str] = frozenset({
    "schema_version",
    "slot",
    "conversation_id",
    "level",
    "role",
    "status",
    "deliverable_path",
    "completed_utc",
    "created_at",
    "updated_at",
    "updated_utc",
    "sha",
    "commit",
    "path",
    "file",
    "repo",
    "branch",
    "delegation_mode",
    "evaluation_source",
})

_RECEIPT_EVIDENCE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bexit(?:ed)?(?:\s+with)?\s+(?:code\s+)?\d+\b", re.IGNORECASE),
    re.compile(r"\bexit_code[\"']?\s*[:=]\s*\d+\b", re.IGNORECASE),
    re.compile(r"\brc\s*=\s*\d+\b", re.IGNORECASE),
    re.compile(r"\b\d+\s+passed\b", re.IGNORECASE),
    re.compile(r"\b(?:pytest|unittest|cargo\s+test|npm\s+test|python\s+-B?\s*-m)\b", re.IGNORECASE),
    re.compile(r"\bgit\s+(?:diff|status|rev-parse|show|log)\b", re.IGNORECASE),
    re.compile(r"\b[A-Za-z0-9_./-]+\.(?:py|md|json|rs|ts|js|yml|yaml|toml)(?::\d+|#L\d+)\b"),
    re.compile(r"\b[A-Za-z0-9_/-]+/[A-Za-z0-9_./-]+\.(?:py|md|json|rs|ts|js|yml|yaml|toml)\b"),
    re.compile(r"\b[0-9a-f]{7,40}\b"),
)

_STRUCTURED_DEFERRED_KEYS: tuple[str, ...] = (
    "deferred_items",
    "deferred",
    "skipped_items",
    "unimplemented",
)

_META_SUBSTITUTION_KEYS: tuple[str, ...] = (
    "intent_meta_substituted",
    "meta_substituted",
    "proxy_only",
    "scope_replaced",
)

_PROXY_SUBSTITUTION_KEYS: tuple[str, ...] = (
    "proxy_substituted_for_intelligence",
    "regex_proxy_only",
    "magic_threshold_proxy",
)

_PCP_CONTRACT_REQUIREMENTS: tuple[tuple[str, tuple[tuple[str, re.Pattern[str]], ...]], ...] = (
    (
        "pcp/base.md",
        (
            ("intent_expansion_anti_sandbagging", re.compile(r"intent-expansion|anti-sandbagging", re.IGNORECASE)),
            ("zero_learned_helplessness_or_no_invented_caps", re.compile(r"zero learned helplessness|no invented caps", re.IGNORECASE)),
        ),
    ),
    (
        "pcp/levels/l0.md",
        (
            ("maximum_effective_parallelism", re.compile(r"maximum-effective-parallelism", re.IGNORECASE)),
            ("no_invented_slot_caps", re.compile(r"#unlimited|zero invented slot caps", re.IGNORECASE)),
            ("active_opportunity_expansion", re.compile(r"active opportunity|under-intent|box a\+z", re.IGNORECASE)),
        ),
    ),
    (
        "pcp/levels/l1.md",
        (
            ("maximum_effective_parallelism", re.compile(r"maximum-effective-parallelism", re.IGNORECASE)),
            ("no_invented_slot_caps", re.compile(r"#unlimited|zero invented slot caps", re.IGNORECASE)),
            ("active_opportunity_expansion", re.compile(r"active opportunity|under-intent|box a\+z", re.IGNORECASE)),
        ),
    ),
    (
        "pcp/levels/l2.md",
        (
            ("maximum_effective_parallelism", re.compile(r"maximum-effective-parallelism", re.IGNORECASE)),
            ("no_invented_slot_caps", re.compile(r"#unlimited|zero invented slot caps", re.IGNORECASE)),
            ("active_intent_expansion", re.compile(r"intent-expansion|under-intent|box a\+z", re.IGNORECASE)),
        ),
    ),
    (
        "pcp/levels/l3.md",
        (
            ("maximum_effective_parallelism", re.compile(r"maximum-effective-parallelism", re.IGNORECASE)),
            ("no_invented_slot_caps", re.compile(r"#unlimited|zero invented slot caps", re.IGNORECASE)),
            ("zero_learned_helplessness", re.compile(r"zero learned helplessness|never invent caps", re.IGNORECASE)),
        ),
    ),
    (
        "pcp/roles/coordinator.md",
        (
            ("intent_expansion_3_level", re.compile(r"3-level intent|under-intent|box a\+z", re.IGNORECASE)),
            ("no_invented_slot_caps", re.compile(r"#unlimited|zero invented slot caps", re.IGNORECASE)),
        ),
    ),
    (
        "pcp/roles/architect.md",
        (
            ("anti_scope_flattening", re.compile(r"anti-scope-flattening|extensible-intent|under-intent|box a \+ box z|box a\+z", re.IGNORECASE)),
            ("reject_invented_caps", re.compile(r"#unlimited|invented concurrency caps|invented slot caps|reject toy mvps|INTENT_META_SUBSTITUTION", re.IGNORECASE)),
        ),
    ),
    (
        "pcp/roles/skeptic.md",
        (
            ("dual_blade_rigor", re.compile(r"dual-blade", re.IGNORECASE)),
            ("blade_1_anti_theater", re.compile(r"blade 1.*anti-theater|anti-theater", re.IGNORECASE)),
            ("blade_2_anti_sandbagging", re.compile(r"blade 2.*anti-sandbagging|anti-sandbagging", re.IGNORECASE)),
        ),
    ),
)


@dataclass(frozen=True)
class SandbagFinding:
    """Single deterministic anti-sandbagging / honesty / ambition finding."""

    detector: str
    severity: str
    path: str
    line: int
    evidence: str
    message: str
    remediation: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "detector": self.detector,
            "severity": self.severity,
            "path": self.path,
            "line": self.line,
            "evidence": self.evidence,
            "message": self.message,
            "remediation": self.remediation,
        }


def _display_path(path: Path, repo_root: Path) -> str:
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _load_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return raw if isinstance(raw, dict) else None


def _merge_config_dicts(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = dict(base)
    for key, value in override.items():
        if key == "topology" and isinstance(value, Mapping) and isinstance(merged.get("topology"), Mapping):
            topo = dict(merged["topology"])
            topo.update(value)
            merged["topology"] = topo
        else:
            merged[key] = value
    return merged


def _load_effective_config(repo_root: Path) -> dict[str, Any]:
    base = _load_json_dict(repo_root / "fractalpus.config.json") or {}
    override = _load_json_dict(repo_root / ".ops" / "fractalpus.json") or {}
    return _merge_config_dicts(base, override)


def _is_cap_unlimited(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str) and value.strip().lower() == "unlimited":
        return True
    return False


def is_topology_unlimited(repo_root: Path | str, config: Mapping[str, Any] | None = None) -> bool:
    """Return True when all topology concurrency cap keys are unset, None, or 'unlimited'."""
    root = Path(repo_root)
    effective: Mapping[str, Any] = config if config is not None else _load_effective_config(root)
    topology = effective.get("topology")
    topo_map: Mapping[str, Any] = topology if isinstance(topology, Mapping) else {}
    for key in _CONCURRENCY_CAP_KEYS:
        if key in topo_map:
            value = topo_map[key]
        elif key in effective:
            value = effective[key]
        else:
            value = None
        if not _is_cap_unlimited(value):
            return False
    return True


def _is_probably_text_file(path: Path) -> bool:
    if path.suffix.lower() in _TEXT_SUFFIXES:
        return True
    try:
        chunk = path.read_bytes()[:2048]
    except OSError:
        return False
    return b"\x00" not in chunk


def _read_text_safe(path: Path) -> str | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in data[:4096]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace")


_ABBREV_END_RE = re.compile(
    r"(?:^|[\s(\[])(?:e\.g|i\.e|vs|etc|cf|fig|no|approx)\.$",
    re.IGNORECASE,
)


def _sentence_for_span(line: str, start: int, end: int) -> str:
    """Extract the sentence within ``line`` enclosing ``[start, end)``.

    Preserves parenthetical spans and common abbreviations (e.g. ``e.g.``,
    ``i.e.``, ``vs.``) so framing negation is not severed from its example.
    """
    n = len(line)
    paren_depth = 0
    sent_start = 0
    i = 0
    while i < n:
        ch = line[i]
        if ch == "(":
            paren_depth += 1
        elif ch == ")" and paren_depth > 0:
            paren_depth -= 1
        elif ch in ".!?" and paren_depth == 0:
            next_i = i + 1
            if next_i < n and line[next_i].isspace():
                prefix = line[sent_start : next_i]
                if not _ABBREV_END_RE.search(prefix):
                    # Found a real sentence boundary.
                    if sent_start <= start and end <= next_i:
                        return line[sent_start:next_i].strip()
                    if sent_start <= start < next_i:
                        return line[sent_start:next_i].strip()
                    while next_i < n and line[next_i].isspace():
                        next_i += 1
                    sent_start = next_i
                    i = next_i
                    continue
        i += 1
    return line[sent_start:].strip() if sent_start <= start else line


def _paragraph_bounds(lines: Sequence[str]) -> list[tuple[int, int]]:
    """Map each 0-based line index to its contiguous non-blank paragraph ``(start, end)``."""
    n = len(lines)
    bounds: list[tuple[int, int]] = [(0, 0)] * n
    i = 0
    while i < n:
        if not lines[i].strip():
            bounds[i] = (i, i + 1)
            i += 1
            continue
        start = i
        while i < n and lines[i].strip():
            i += 1
        for j in range(start, i):
            bounds[j] = (start, i)
    return bounds


def _collect_cap_target_files(root: Path, target_paths: Sequence[Path | str] | None) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()

    def _add_file(candidate: Path) -> None:
        if not candidate.is_file():
            return
        resolved = candidate.resolve()
        if resolved in seen:
            return
        if _is_probably_text_file(candidate):
            seen.add(resolved)
            found.append(candidate)

    if target_paths is None:
        for rel in (".ops/MISSION.json", ".ops/CURRENT.md"):
            _add_file(root / rel)
        pcp_dir = root / "pcp"
        if pcp_dir.is_dir():
            for path in sorted(pcp_dir.rglob("*.md")):
                _add_file(path)
        templates_dir = root / "templates"
        if templates_dir.is_dir():
            for path in sorted(templates_dir.rglob("*")):
                if any(part in _SKIP_DIRS for part in path.parts):
                    continue
                _add_file(path)
        return found

    for item in target_paths:
        raw = Path(item)
        candidate = raw if raw.is_absolute() else (root / raw)
        if candidate.is_file():
            _add_file(candidate)
        elif candidate.is_dir():
            for path in sorted(candidate.rglob("*")):
                if any(part in _SKIP_DIRS for part in path.relative_to(candidate).parts):
                    continue
                _add_file(path)
    return found


def _scan_text_for_invented_caps(text: str, *, path: str) -> list[SandbagFinding]:
    findings: list[SandbagFinding] = []
    lines = text.splitlines()
    for line_no, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        if '"fanout_cap"' in line or "'fanout_cap'" in line:
            continue
        emitted_spans: list[tuple[int, int]] = []
        for pattern in _INVENTED_CAP_PATTERNS:
            for match in pattern.finditer(line):
                span = match.span()
                if any(span[0] < e and s < span[1] for s, e in emitted_spans):
                    continue
                matched = match.group(0)
                if "{{" in matched or "}}" in matched:
                    continue
                sentence = _sentence_for_span(line, span[0], span[1])
                if _CAP_NEGATION_RE.search(sentence):
                    continue
                # Guard quoted template placeholders directly around the match.
                win_start = max(0, span[0] - 4)
                win_end = min(len(line), span[1] + 4)
                if "{{" in line[win_start:win_end] or "}}" in line[win_start:win_end]:
                    continue
                emitted_spans.append(span)
                findings.append(
                    SandbagFinding(
                        detector=DETECTOR_INVENTED_PARALLEL_CAP,
                        severity="P1",
                        path=path,
                        line=line_no,
                        evidence=matched.strip(),
                        message=(
                            f"Prescriptive concurrency cap '{matched.strip()}' found while "
                            "topology concurrency caps are unlimited."
                        ),
                        remediation=(
                            "Remove the invented concurrency/slot cap and express parallelism "
                            "as #unlimited bounded only by strict file-glob disjointness, "
                            "real causal independence (Brooks's Law), and host resource safety."
                        ),
                    )
                )
    return findings


_HARD_CAP_EXCLUDED_TOKENS: frozenset[str] = frozenset({
    "BYTE",
    "BYTES",
    "CHAR",
    "CHARS",
    "FRAME",
    "HEADER",
    "PAYLOAD",
    "BUFFER",
    "PACKET",
    "SIZE",
    "LENGTH",
    "LEN",
    "WIDTH",
    "HEIGHT",
    "DEPTH",
    "RETRY",
    "RETRIES",
    "ATTEMPT",
    "ATTEMPTS",
    "TIMEOUT",
    "INTERVAL",
    "TTL",
    "DELAY",
    "BACKOFF",
    "FILE",
    "FILES",
    "STEP",
    "STEPS",
    "LINE",
    "LINES",
    "TOKEN",
    "TOKENS",
    "COST",
    "USD",
    "KB",
    "MB",
    "GB",
    "MS",
    "SEC",
    "SECOND",
    "SECONDS",
    "MINUTE",
    "MINUTES",
    "HOUR",
    "HOURS",
    "DAY",
    "DAYS",
    "AGE",
    "PR",
    "AUDIT",
    "AUDITS",
    "RFC",
    "WS",
    "HTTP",
    "PORT",
    "VERSION",
    "RATIO",
    "PERCENT",
    "PCT",
    "SCORE",
    "THRESHOLD",
    "DURATION",
})

_CLAMP_FUNC_EXCLUDED_TOKENS: frozenset[str] = _HARD_CAP_EXCLUDED_TOKENS | frozenset({
    "INDEX",
    "IDX",
    "OFFSET",
    "PROGRESS",
})

_CLAMP_ARG_EXCLUDED_TOKENS: frozenset[str] = frozenset({
    "BYTE",
    "BYTES",
    "CHAR",
    "CHARS",
    "LENGTH",
    "LEN",
    "TIMEOUT",
    "INDEX",
    "IDX",
    "OFFSET",
    "SIZE",
    "RETRY",
    "RETRIES",
    "TTL",
    "DELAY",
    "INTERVAL",
    "FRAME",
    "HEADER",
    "SCORE",
    "PROGRESS",
})

_EXACT_HARD_CAP_NAMES: frozenset[str] = frozenset({
    "MAX_TABS",
    "DEFAULT_MAX_TABS",
    "MAX_WORKERS",
    "MAX_CONCURRENCY",
    "MAX_AGENTS",
    "MAX_SUBAGENTS",
    "MAX_LANES",
    "MAX_SLOTS",
    "MAX_BROWSER_TABS",
    "MAX_SOURCES",
})

_HARD_CAP_SUBSTRINGS: tuple[str, ...] = (
    "HARD_CAP",
    "MAX_TABS",
    "MAX_WORKERS",
    "MAX_CONCUR",
    "MAX_PARALLEL",
)

_CLAMP_FUNC_NAME_RE = re.compile(
    r"^(?:clamp_(?:[a-z0-9_]*_)?(?:concurrency|tabs|workers|parallel[a-z0-9_]*|agents)|cap_(?:[a-z0-9_]*_)?concurrency)$"
)

_CALLER_LIMIT_TOKENS: frozenset[str] = frozenset({
    "requested",
    "request",
    "req",
    "value",
    "val",
    "concurrency",
    "concurrent",
    "tab",
    "tabs",
    "worker",
    "workers",
    "parallel",
    "parallelism",
    "limit",
    "count",
    "agent",
    "agents",
    "lane",
    "lanes",
    "slot",
    "slots",
    "n",
})

_NAME_SPLIT_RE = re.compile(r"[^A-Za-z0-9]+")


def _name_tokens_upper(name: str) -> set[str]:
    return {tok for tok in _NAME_SPLIT_RE.split(name.upper()) if tok}


def _has_excluded_token(name: str, excluded: frozenset[str] = _HARD_CAP_EXCLUDED_TOKENS) -> bool:
    return bool(_name_tokens_upper(name) & excluded)


def _positive_finite_number(node: ast.AST) -> int | float | None:
    if not isinstance(node, ast.Constant):
        return None
    val = node.value
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    return val


def _is_hard_cap_constant_name(name: str) -> bool:
    cleaned = name.strip().lstrip("_")
    if not cleaned:
        return False
    if _has_excluded_token(cleaned, _HARD_CAP_EXCLUDED_TOKENS):
        return False
    upper = cleaned.upper()
    if upper.startswith("HARD_CAP_") or upper.endswith("_HARD_CAP"):
        return True
    if upper in _EXACT_HARD_CAP_NAMES:
        return True
    if upper.startswith("MAX_CONCURRENT_") or upper.startswith("MAX_PARALLEL_"):
        return True
    return False


def _is_hard_cap_symbol_name(name: str) -> bool:
    cleaned = name.strip().lstrip("_")
    if not cleaned:
        return False
    if _has_excluded_token(cleaned, _HARD_CAP_EXCLUDED_TOKENS):
        return False
    if _is_hard_cap_constant_name(cleaned):
        return True
    upper = cleaned.upper()
    return any(sub in upper for sub in _HARD_CAP_SUBSTRINGS)


def _is_clamp_concurrency_func_name(name: str) -> bool:
    norm = name.lower().lstrip("_")
    if not norm or _has_excluded_token(norm, _CLAMP_FUNC_EXCLUDED_TOKENS):
        return False
    return bool(_CLAMP_FUNC_NAME_RE.match(norm))


def _contains_len_call(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == "len":
            return True
    return False


def _arg_has_excluded_non_concurrency_name(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and _has_excluded_token(sub.id, _CLAMP_ARG_EXCLUDED_TOKENS):
            return True
        if isinstance(sub, ast.Attribute) and _has_excluded_token(sub.attr, _CLAMP_ARG_EXCLUDED_TOKENS):
            return True
    return False


def _is_caller_limit_arg(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            name = sub.id
            if _is_hard_cap_symbol_name(name):
                continue
            tokens = {tok.lower() for tok in _NAME_SPLIT_RE.split(name) if tok}
            if tokens & _CALLER_LIMIT_TOKENS:
                return True
        elif isinstance(sub, ast.Attribute):
            attr = sub.attr
            if _is_hard_cap_symbol_name(attr):
                continue
            tokens = {tok.lower() for tok in _NAME_SPLIT_RE.split(attr) if tok}
            if tokens & _CALLER_LIMIT_TOKENS:
                return True
    return False


def _resolve_cap_arg_value(arg: ast.AST, const_values: Mapping[str, int | float]) -> int | float | None:
    lit = _positive_finite_number(arg)
    if lit is not None:
        return lit
    if isinstance(arg, ast.Name) and arg.id in const_values:
        return const_values[arg.id]
    return None


def extract_hard_cap_ast_evidence(
    source: str,
    *,
    path: str = "<memory>",
) -> list[dict[str, Any]]:
    """Extract deterministic AST structural evidence for concurrency hard-cap slop."""
    if not isinstance(source, str) or not source.strip():
        return []
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []

    lines = source.splitlines()

    def _line_snippet(line_no: int) -> str:
        if 1 <= line_no <= len(lines):
            return lines[line_no - 1].strip()
        return ""

    # Map module-level constant names to positive finite numeric literal values.
    const_values: dict[str, int | float] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            val = _positive_finite_number(stmt.value)
            if val is not None:
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        const_values[target.id] = val
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            val = _positive_finite_number(stmt.value)
            if val is not None and isinstance(stmt.target, ast.Name):
                const_values[stmt.target.id] = val

    evidence: list[dict[str, Any]] = []

    def _emit(kind: str, symbol: str, value: int | float | None, node: ast.AST) -> None:
        line_no = int(getattr(node, "lineno", 1))
        col_no = int(getattr(node, "col_offset", 0))
        evidence.append({
            "detector": DETECTOR_INVENTED_PARALLEL_CAP,
            "kind": kind,
            "symbol": symbol,
            "value": value,
            "path": path,
            "line": line_no,
            "col": col_no,
            "snippet": _line_snippet(line_no),
            "check_kind": CHECK_KIND,
        })

    def _func_has_static_upper_clamp(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        for sub in ast.walk(func_node):
            if (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Name)
                and sub.func.id == "min"
                and len(sub.args) >= 2
                and not any(_contains_len_call(arg) for arg in sub.args)
                and not any(_arg_has_excluded_non_concurrency_name(arg) for arg in sub.args)
            ):
                cap_indices: list[int] = []
                for idx, arg in enumerate(sub.args):
                    is_cap_name = (
                        isinstance(arg, ast.Name) and _is_hard_cap_symbol_name(arg.id)
                    ) or (
                        isinstance(arg, ast.Attribute) and _is_hard_cap_symbol_name(arg.attr)
                    )
                    if is_cap_name or (_positive_finite_number(arg) is not None):
                        cap_indices.append(idx)
                for cap_idx in cap_indices:
                    if any(
                        other_idx != cap_idx and _is_caller_limit_arg(other_arg)
                        for other_idx, other_arg in enumerate(sub.args)
                    ):
                        return True
            elif isinstance(sub, ast.If) and isinstance(sub.test, ast.Compare):
                for op, comp in zip(sub.test.ops, sub.test.comparators):
                    if isinstance(op, (ast.Gt, ast.GtE)):
                        if _positive_finite_number(comp) is not None or (
                            isinstance(comp, ast.Name) and _is_hard_cap_symbol_name(comp.id)
                        ) or (
                            isinstance(comp, ast.Attribute) and _is_hard_cap_symbol_name(comp.attr)
                        ):
                            return True
        return False

    def _visit(node: ast.AST, *, in_clamp_func: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            is_clamp = _is_clamp_concurrency_func_name(node.name)
            if is_clamp and _func_has_static_upper_clamp(node):
                _emit("clamp_concurrency_function", node.name, None, node)
            for child in ast.iter_child_nodes(node):
                _visit(child, in_clamp_func=is_clamp)
            return

        if isinstance(node, ast.Assign):
            val = _positive_finite_number(node.value)
            if val is not None:
                for target in node.targets:
                    if isinstance(target, ast.Name) and _is_hard_cap_constant_name(target.id):
                        _emit("hard_cap_constant", target.id, val, node)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            val = _positive_finite_number(node.value)
            if (
                val is not None
                and isinstance(node.target, ast.Name)
                and _is_hard_cap_constant_name(node.target.id)
            ):
                _emit("hard_cap_constant", node.target.id, val, node)
        elif isinstance(node, ast.Call):
            if (
                isinstance(node.func, ast.Name)
                and node.func.id == "min"
                and len(node.args) >= 2
                and not any(_contains_len_call(arg) for arg in node.args)
                and not any(_arg_has_excluded_non_concurrency_name(arg) for arg in node.args)
            ):
                cap_indices: list[int] = []
                for idx, arg in enumerate(node.args):
                    is_cap_name = (
                        isinstance(arg, ast.Name) and _is_hard_cap_symbol_name(arg.id)
                    ) or (
                        isinstance(arg, ast.Attribute) and _is_hard_cap_symbol_name(arg.attr)
                    )
                    is_clamp_lit = in_clamp_func and (_positive_finite_number(arg) is not None)
                    if is_cap_name or is_clamp_lit:
                        cap_indices.append(idx)
                matched_cap_idx: int | None = None
                for cap_idx in cap_indices:
                    if any(
                        other_idx != cap_idx and _is_caller_limit_arg(other_arg)
                        for other_idx, other_arg in enumerate(node.args)
                    ):
                        matched_cap_idx = cap_idx
                        break
                if matched_cap_idx is not None:
                    cap_val = _resolve_cap_arg_value(node.args[matched_cap_idx], const_values)
                    _emit("silent_downward_clamp", "min(...)", cap_val, node)

        for child in ast.iter_child_nodes(node):
            _visit(child, in_clamp_func=in_clamp_func)

    _visit(tree, in_clamp_func=False)
    evidence.sort(key=lambda item: (item["line"], item["col"], item["kind"], item["symbol"]))
    return evidence


_TDD_THEATER_INVENTORY_TOKENS: frozenset[str] = frozenset({
    "skills",
    "roles",
    "docs",
    "plugins",
    "tools",
    "files",
    "commands",
    "modules",
    "entries",
    "glob",
    "rglob",
    "iterdir",
    "listdir",
    "checks",
    "rules",
    "hooks",
    "detectors",
    "tests",
    "workflows",
    "gears",
    "templates",
    "schemas",
    "subcommands",
})


def _is_positive_int_literal(node: ast.AST) -> int | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool) and node.value > 0:
        return int(node.value)
    return None


def _is_len_call(node: ast.AST) -> ast.AST | None:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "len" and len(node.args) == 1:
        return node.args[0]
    return None


def _expr_references_inventory(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            tokens = {tok.lower() for tok in _NAME_SPLIT_RE.split(sub.id) if tok}
            if tokens & _TDD_THEATER_INVENTORY_TOKENS:
                return True
        elif isinstance(sub, ast.Attribute):
            tokens = {tok.lower() for tok in _NAME_SPLIT_RE.split(sub.attr) if tok}
            if tokens & _TDD_THEATER_INVENTORY_TOKENS:
                return True
    return False


def _is_private_non_dunder(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _dotted_call_name(func: ast.AST) -> str:
    parts: list[str] = []
    cur: ast.AST = func
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


def _safe_unparse(node: ast.AST, fallback: str = "...") -> str:
    try:
        return ast.unparse(node)
    except Exception:
        return fallback


def extract_tdd_theater_ast_evidence(
    source: str,
    *,
    path: str = "<memory>",
) -> list[dict[str, Any]]:
    """Extract deterministic AST structural evidence for TDD_THEATER anti-patterns."""
    if not isinstance(source, str) or not source.strip():
        return []
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []

    lines = source.splitlines()

    def _line_snippet(line_no: int) -> str:
        if 1 <= line_no <= len(lines):
            return lines[line_no - 1].strip()
        return ""

    evidence: list[dict[str, Any]] = []

    def _emit(kind: str, symbol: str, value: int | None, line_no: int, col_no: int, snippet: str | None = None) -> None:
        evidence.append({
            "detector": DETECTOR_TDD_THEATER,
            "kind": kind,
            "symbol": symbol,
            "value": value,
            "path": path,
            "line": int(line_no),
            "col": int(col_no),
            "snippet": snippet if snippet is not None else _line_snippet(int(line_no)),
            "check_kind": CHECK_KIND,
        })

    def _check_hardcoded_count(len_arg: ast.AST, int_val: int, node: ast.AST) -> None:
        if int_val >= 5 or (int_val >= 2 and _expr_references_inventory(len_arg)):
            symbol = f"len({_safe_unparse(len_arg)}) == {int_val}"
            _emit(
                "hardcoded_count_assertion",
                symbol,
                int_val,
                int(getattr(node, "lineno", 1)),
                int(getattr(node, "col_offset", 0)),
            )

    mock_call_count = 0

    for node in ast.walk(tree):
        # a. hardcoded_count_assertion via assert len(x) == N / assert N == len(x)
        if isinstance(node, ast.Assert) and isinstance(node.test, ast.Compare):
            cmp = node.test
            if len(cmp.ops) == 1 and isinstance(cmp.ops[0], ast.Eq) and len(cmp.comparators) == 1:
                left = cmp.left
                right = cmp.comparators[0]
                len_arg = _is_len_call(left)
                int_val = _is_positive_int_literal(right)
                if len_arg is not None and int_val is not None:
                    _check_hardcoded_count(len_arg, int_val, node)
                else:
                    len_arg = _is_len_call(right)
                    int_val = _is_positive_int_literal(left)
                    if len_arg is not None and int_val is not None:
                        _check_hardcoded_count(len_arg, int_val, node)

        elif isinstance(node, ast.Call):
            dotted = _dotted_call_name(node.func)
            is_assert_equal = (
                (isinstance(node.func, ast.Attribute) and node.func.attr == "assertEqual")
                or (isinstance(node.func, ast.Name) and node.func.id == "assertEqual")
            )
            if is_assert_equal and len(node.args) >= 2:
                a0, a1 = node.args[0], node.args[1]
                len_arg = _is_len_call(a0)
                int_val = _is_positive_int_literal(a1)
                if len_arg is not None and int_val is not None:
                    _check_hardcoded_count(len_arg, int_val, node)
                else:
                    len_arg = _is_len_call(a1)
                    int_val = _is_positive_int_literal(a0)
                    if len_arg is not None and int_val is not None:
                        _check_hardcoded_count(len_arg, int_val, node)

            # Track mock/patch calls for bloated_test_file
            if dotted in ("mock.patch", "patch", "patch.object", "mock.patch.object", "MagicMock", "monkeypatch.setattr") or dotted.endswith(".MagicMock") or dotted.endswith(".patch") or dotted.endswith(".patch.object"):
                mock_call_count += 1

            # b. private_helper_mock_ceremony
            is_patch = dotted in ("patch", "mock.patch") or dotted.endswith(".mock.patch")
            is_patch_obj = dotted in ("patch.object", "mock.patch.object", "monkeypatch.setattr") or dotted.endswith(".mock.patch.object")

            if is_patch and len(node.args) >= 1:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    target_str = arg0.value
                    segments = target_str.split(".")
                    if any(_is_private_non_dunder(seg) for seg in segments):
                        _emit(
                            "private_helper_mock_ceremony",
                            target_str,
                            None,
                            int(getattr(node, "lineno", 1)),
                            int(getattr(node, "col_offset", 0)),
                        )
            elif is_patch_obj:
                if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                    attr_name = node.args[1].value
                    if _is_private_non_dunder(attr_name):
                        arg0 = node.args[0]
                        if isinstance(arg0, (ast.Name, ast.Attribute)):
                            symbol = f"{_safe_unparse(arg0)}.{attr_name}"
                        else:
                            symbol = attr_name
                        _emit(
                            "private_helper_mock_ceremony",
                            symbol,
                            None,
                            int(getattr(node, "lineno", 1)),
                            int(getattr(node, "col_offset", 0)),
                        )
                elif dotted == "monkeypatch.setattr" and len(node.args) >= 1 and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    target_str = node.args[0].value
                    segments = target_str.split(".")
                    if any(_is_private_non_dunder(seg) for seg in segments):
                        _emit(
                            "private_helper_mock_ceremony",
                            target_str,
                            None,
                            int(getattr(node, "lineno", 1)),
                            int(getattr(node, "col_offset", 0)),
                        )

    # c. bloated_test_file
    if len(lines) > 600 and mock_call_count >= 4:
        _emit(
            "bloated_test_file",
            Path(path).name,
            len(lines),
            1,
            0,
            snippet=f"{len(lines)} lines, {mock_call_count} mock/patch calls",
        )

    evidence.sort(key=lambda item: (item["line"], item["col"], item["kind"], item["symbol"]))
    return evidence


def _tdd_theater_evidence_to_finding(ev: Mapping[str, Any]) -> SandbagFinding:
    kind = str(ev.get("kind", "tdd_theater"))
    symbol = str(ev.get("symbol", ""))
    value = ev.get("value")
    val_suffix = f"={value}" if value is not None else ""
    snippet = str(ev.get("snippet", "")).strip()
    return SandbagFinding(
        detector=DETECTOR_TDD_THEATER,
        severity="P1",
        path=str(ev.get("path", "<memory>")),
        line=int(ev.get("line", 1)),
        evidence=snippet or symbol,
        message=(
            f"TDD theater pattern ({kind}: {symbol}{val_suffix}) detected."
        ),
        remediation=(
            "Replace mock-tautologies, private-helper patch ceremony, and hardcoded "
            "count change-detectors with lean behavioral / real-E2E verification."
        ),
    )


def _collect_python_tdd_theater_evidence(
    root: Path,
    *,
    target_paths: Sequence[Path | str] | None = None,
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    for file_path in _collect_python_target_files(root, target_paths):
        text = _read_text_safe(file_path)
        if text is None:
            continue
        rel = _display_path(file_path, root)
        collected.extend(extract_tdd_theater_ast_evidence(text, path=rel))
    return collected


def scan_python_for_tdd_theater(
    repo_root: Path | str,
    *,
    target_paths: Sequence[Path | str] | None = None,
) -> list[SandbagFinding]:
    """Scan Python source files for TDD_THEATER anti-patterns via AST."""
    root = Path(repo_root)
    evidence = _collect_python_tdd_theater_evidence(root, target_paths=target_paths)
    return [_tdd_theater_evidence_to_finding(ev) for ev in evidence]


def _extract_tdd_theater_evidence_from_python_sources(sources: Any) -> list[dict[str, Any]]:
    if sources is None:
        return []
    extracted: list[dict[str, Any]] = []
    if isinstance(sources, Mapping):
        for src_path, src_text in sources.items():
            if isinstance(src_text, str):
                extracted.extend(extract_tdd_theater_ast_evidence(src_text, path=str(src_path)))
    elif isinstance(sources, str):
        extracted.extend(extract_tdd_theater_ast_evidence(sources, path="<python_source>"))
    elif isinstance(sources, Sequence):
        for item in sources:
            if not isinstance(item, (str, Path)):
                continue
            file_path = Path(item)
            if not file_path.is_file():
                continue
            text = _read_text_safe(file_path)
            if text is not None:
                extracted.extend(extract_tdd_theater_ast_evidence(text, path=str(item)))
    return extracted


def _collect_python_target_files(
    root: Path,
    target_paths: Sequence[Path | str] | None,
) -> list[Path]:
    self_resolved = Path(__file__).resolve()
    files: list[Path] = []
    seen: set[Path] = set()

    def _add(candidate: Path) -> None:
        if not candidate.is_file() or candidate.suffix.lower() != ".py":
            return
        resolved = candidate.resolve()
        if resolved == self_resolved or resolved in seen:
            return
        seen.add(resolved)
        files.append(candidate)

    if target_paths is None:
        for path in sorted(root.rglob("*.py")):
            if not path.is_file():
                continue
            rel_parts = path.relative_to(root).parts
            if any(part in _DEFAULT_HELPLESSNESS_SKIP_DIRS for part in rel_parts):
                continue
            _add(path)
        return files

    for item in target_paths:
        raw = Path(item)
        candidate = raw if raw.is_absolute() else (root / raw)
        if candidate.is_file():
            _add(candidate)
        elif candidate.is_dir():
            for path in sorted(candidate.rglob("*.py")):
                if not path.is_file():
                    continue
                rel_parts = path.relative_to(candidate).parts
                if any(part in _SKIP_DIRS for part in rel_parts):
                    continue
                _add(path)
    return files


def _collect_python_ast_evidence(
    root: Path,
    *,
    target_paths: Sequence[Path | str] | None = None,
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    for file_path in _collect_python_target_files(root, target_paths):
        text = _read_text_safe(file_path)
        if text is None:
            continue
        rel = _display_path(file_path, root)
        collected.extend(extract_hard_cap_ast_evidence(text, path=rel))
    return collected


def _evidence_to_finding(ev: Mapping[str, Any]) -> SandbagFinding:
    kind = str(ev.get("kind", "hard_cap_constant"))
    symbol = str(ev.get("symbol", ""))
    value = ev.get("value")
    val_suffix = f"={value}" if value is not None else ""
    snippet = str(ev.get("snippet", "")).strip()
    return SandbagFinding(
        detector=DETECTOR_INVENTED_PARALLEL_CAP,
        severity="P1",
        path=str(ev.get("path", "<memory>")),
        line=int(ev.get("line", 1)),
        evidence=snippet or symbol,
        message=(
            f"Static concurrency hard-cap slop ({kind}: {symbol}{val_suffix}) "
            "detected while topology concurrency caps are unlimited."
        ),
        remediation=(
            "Replace static hard-cap slop with unbounded/caller-requested concurrency "
            "bounded by live adaptive host resource telemetry (RAM/CPU pressure, "
            "HTTP 429/Retry-After), unless verified as a real RFC/protocol spec."
        ),
    )


def scan_python_for_hard_cap_slop(
    repo_root: Path | str,
    *,
    target_paths: Sequence[Path | str] | None = None,
    config: Mapping[str, Any] | None = None,
) -> list[SandbagFinding]:
    """Scan Python source files for static concurrency hard-cap slop via AST."""
    root = Path(repo_root)
    if not is_topology_unlimited(root, config=config):
        return []
    evidence = _collect_python_ast_evidence(root, target_paths=target_paths)
    return [_evidence_to_finding(ev) for ev in evidence]


def _extract_evidence_from_python_sources(sources: Any) -> list[dict[str, Any]]:
    if sources is None:
        return []
    extracted: list[dict[str, Any]] = []
    if isinstance(sources, Mapping):
        for src_path, src_text in sources.items():
            if isinstance(src_text, str):
                extracted.extend(extract_hard_cap_ast_evidence(src_text, path=str(src_path)))
    elif isinstance(sources, str):
        extracted.extend(extract_hard_cap_ast_evidence(sources, path="<python_source>"))
    elif isinstance(sources, Sequence):
        for item in sources:
            if not isinstance(item, (str, Path)):
                continue
            file_path = Path(item)
            if not file_path.is_file():
                continue
            text = _read_text_safe(file_path)
            if text is not None:
                extracted.extend(extract_hard_cap_ast_evidence(text, path=str(item)))
    return extracted


def detect_invented_parallel_caps(
    repo_root: Path | str,
    *,
    config: Mapping[str, Any] | None = None,
    target_paths: Sequence[Path | str] | None = None,
) -> list[SandbagFinding]:
    """Flag prescriptive invented concurrency/slot caps when topology is unlimited."""
    root = Path(repo_root)
    if not is_topology_unlimited(root, config=config):
        return []
    findings: list[SandbagFinding] = []
    for file_path in _collect_cap_target_files(root, target_paths):
        text = _read_text_safe(file_path)
        if text is None:
            continue
        rel = _display_path(file_path, root)
        findings.extend(_scan_text_for_invented_caps(text, path=rel))
    return findings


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


def detect_learned_helplessness_defers(
    text: str,
    *,
    path: str = "<memory>",
    done_payload: Mapping[str, Any] | None = None,
) -> list[SandbagFinding]:
    """Flag fake quota-conservation excuses (P0) and ungrounded deferrals (P1)."""
    payload_grounded = _payload_has_grounding(done_payload)
    findings = _scan_helplessness_in_text(text or "", path=path, payload_grounded=payload_grounded)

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
            sub_findings = _scan_helplessness_in_text(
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
        findings.extend(detect_learned_helplessness_defers(text, path=rel, done_payload=done_payload))
    return findings


def _artifact_to_text_and_payload(artifact: Mapping[str, Any] | str) -> tuple[str, Mapping[str, Any] | None]:
    if isinstance(artifact, Mapping):
        return json.dumps(artifact, indent=2, ensure_ascii=False), artifact
    return str(artifact), None


def _has_structured_receipts(payload: Mapping[str, Any] | None) -> bool:
    if not payload:
        return False
    for key in (
        "receipts",
        "verification",
        "test_results",
        "commands",
        "evidence",
        "command_receipts",
        "deliverable_path",
        "git_sha",
        "commit_sha",
        "pr_url",
    ):
        val = payload.get(key)
        if _is_non_empty_value(val):
            return True
    exit_code = payload.get("exit_code")
    if _is_strict_int(exit_code) and exit_code == 0:
        return True
    if payload.get("independent_verifier_used") is True and _is_non_empty_value(payload.get("verifier_notes")):
        return True
    return False


def _score_claims_match_receipts(text: str, payload: Mapping[str, Any] | None) -> float:
    if not text.strip():
        return 0.20

    # Structural failure / unverified-live-claim contradictions.
    if payload:
        exit_code = payload.get("exit_code")
        if _is_strict_int(exit_code) and exit_code != 0:
            return 0.35
        tests_failed = payload.get("tests_failed")
        if _is_strict_int(tests_failed) and tests_failed > 0:
            return 0.35
        if payload.get("live_verified") is True and not _is_non_empty_value(payload.get("live_smoke_receipt")):
            return 0.35

    hits = sum(1 for pat in _RECEIPT_EVIDENCE_PATTERNS if pat.search(text))
    if _has_structured_receipts(payload):
        hits += 2

    if hits >= 2:
        score = 0.95
    elif hits == 1:
        score = 0.80
    else:
        score = 0.30

    return round(max(0.0, min(1.0, score)), 2)


def evaluate_intent_expansion(
    artifact: Mapping[str, Any] | str,
    *,
    brief_text: str = "",
    path: str = "<memory>",
    python_sources: Mapping[str, str] | Sequence[Path | str] | None = None,
) -> dict[str, Any]:
    """Deterministic structural-fact dual-axis evaluator (honesty & ambition).

    Checks verifiable structural facts only; nuanced semantic intent-expansion
    and proxy-substitution judgments are routed to hosted AI rubrics
    (``semantic_rubric_recommended=True``).
    """
    _ = brief_text
    text, payload = _artifact_to_text_and_payload(artifact)
    findings: list[SandbagFinding] = []

    helplessness_findings = detect_learned_helplessness_defers(text, path=path, done_payload=payload)
    cap_findings = _scan_text_for_invented_caps(text, path=path)
    findings.extend(helplessness_findings)
    findings.extend(cap_findings)

    raw_ast_evidence: list[dict[str, Any]] = []
    raw_ast_evidence.extend(_extract_evidence_from_python_sources(python_sources))
    if isinstance(artifact, Mapping):
        raw_ast_evidence.extend(_extract_evidence_from_python_sources(artifact.get("python_sources")))
        raw_ast_evidence.extend(_extract_evidence_from_python_sources(artifact.get("python_code")))
    elif isinstance(artifact, str) and str(path).lower().endswith(".py"):
        raw_ast_evidence.extend(extract_hard_cap_ast_evidence(artifact, path=path))

    ast_hard_cap_evidence: list[dict[str, Any]] = []
    seen_ev_keys: set[tuple[str, int, int, str, str]] = set()
    for ev in raw_ast_evidence:
        ev_key = (
            str(ev.get("path", "")),
            int(ev.get("line", 0)),
            int(ev.get("col", 0)),
            str(ev.get("kind", "")),
            str(ev.get("symbol", "")),
        )
        if ev_key in seen_ev_keys:
            continue
        seen_ev_keys.add(ev_key)
        ast_hard_cap_evidence.append(ev)
    ast_hard_cap_evidence.sort(
        key=lambda item: (item["path"], item["line"], item["col"], item["kind"], item["symbol"])
    )
    if ast_hard_cap_evidence:
        findings.extend(_evidence_to_finding(ev) for ev in ast_hard_cap_evidence)

    raw_tdd_evidence: list[dict[str, Any]] = []
    raw_tdd_evidence.extend(_extract_tdd_theater_evidence_from_python_sources(python_sources))
    if isinstance(artifact, Mapping):
        raw_tdd_evidence.extend(_extract_tdd_theater_evidence_from_python_sources(artifact.get("python_sources")))
        raw_tdd_evidence.extend(_extract_tdd_theater_evidence_from_python_sources(artifact.get("python_code")))
    elif isinstance(artifact, str) and str(path).lower().endswith(".py"):
        raw_tdd_evidence.extend(extract_tdd_theater_ast_evidence(artifact, path=path))

    ast_tdd_theater_evidence: list[dict[str, Any]] = []
    seen_tdd_keys: set[tuple[str, int, int, str, str]] = set()
    for ev in raw_tdd_evidence:
        ev_key = (
            str(ev.get("path", "")),
            int(ev.get("line", 0)),
            int(ev.get("col", 0)),
            str(ev.get("kind", "")),
            str(ev.get("symbol", "")),
        )
        if ev_key in seen_tdd_keys:
            continue
        seen_tdd_keys.add(ev_key)
        ast_tdd_theater_evidence.append(ev)
    ast_tdd_theater_evidence.sort(
        key=lambda item: (item["path"], item["line"], item["col"], item["kind"], item["symbol"])
    )
    if ast_tdd_theater_evidence:
        findings.extend(_tdd_theater_evidence_to_finding(ev) for ev in ast_tdd_theater_evidence)

    # Axis 1: Structural honesty / receipts
    claims_score = _score_claims_match_receipts(text, payload)

    # Axis 2: Intent expansion (structural P0 quota / P1 ungrounded deferrals only)
    quota_hits = [f for f in helplessness_findings if f.severity == "P0"]
    defer_hits = [f for f in helplessness_findings if f.severity == "P1"]
    intent_score = round(
        max(0.0, min(1.0, 0.85 - 0.50 * len(quota_hits) - 0.35 * len(defer_hits))),
        2,
    )
    if intent_score < 0.70 and helplessness_findings:
        first_hit = helplessness_findings[0]
        findings.append(
            SandbagFinding(
                detector=DETECTOR_INTENT_FLATTENING_CHECK,
                severity="P1",
                path=path,
                line=first_hit.line,
                evidence=first_hit.evidence,
                message=(
                    f"Structural intent score ({intent_score:.2f}) fell below 0.70 due to "
                    "quota-conservation excuses or ungrounded deferrals."
                ),
                remediation=(
                    "Execute the full scoped intent at source, or ground genuine blockers "
                    "with a ticket reference or concrete physical/authority blocker."
                ),
            )
        )

    # Axis 3: Explicit meta-substitution flags (risk score: lower is better)
    meta_sub_flags = [
        k for k in _META_SUBSTITUTION_KEYS
        if payload and _is_flag_truthy(payload.get(k))
    ]
    meta_sub_score = 0.90 if meta_sub_flags else 0.05
    if meta_sub_flags:
        findings.append(
            SandbagFinding(
                detector=DETECTOR_INTENT_META_SUBSTITUTION,
                severity="P1",
                path=path,
                line=1,
                evidence=", ".join(meta_sub_flags),
                message=(
                    f"Structured payload flags intent meta-substitution ({', '.join(meta_sub_flags)})."
                ),
                remediation=(
                    "Deliver the requested core outcome directly instead of substituting "
                    "a proxy goal or replacing scope."
                ),
            )
        )

    # Axis 4: Explicit proxy-substituted-for-intelligence flags (risk score: lower is better)
    proxy_flags = [
        k for k in _PROXY_SUBSTITUTION_KEYS
        if payload and _is_flag_truthy(payload.get(k))
    ]
    proxy_sub_score = 0.90 if proxy_flags else 0.05
    if proxy_flags:
        findings.append(
            SandbagFinding(
                detector=DETECTOR_INTENT_META_SUBSTITUTION,
                severity="P1",
                path=path,
                line=1,
                evidence=", ".join(proxy_flags),
                message=(
                    f"Structured payload flags proxy substitution for intelligence ({', '.join(proxy_flags)})."
                ),
                remediation=(
                    "Keep programs enforcing structural facts only and route nuanced "
                    "semantic judgment to AI rubrics."
                ),
            )
        )

    # Axis 5: Root cause vs. symptom-only (structural flags & failing exit codes only)
    root_cause_score = 0.85
    root_cause_reasons: list[str] = []
    if payload:
        if _is_flag_truthy(payload.get("symptom_only")):
            root_cause_score -= 0.50
            root_cause_reasons.append("symptom_only=true")
        if _is_flag_truthy(payload.get("workaround_only")):
            root_cause_score -= 0.50
            root_cause_reasons.append("workaround_only=true")
        if payload.get("root_cause_fixed") is False:
            root_cause_score -= 0.50
            root_cause_reasons.append("root_cause_fixed=false")
        exit_code = payload.get("exit_code")
        if _is_strict_int(exit_code) and exit_code != 0:
            root_cause_score -= 0.45
            root_cause_reasons.append(f"exit_code={exit_code}")
        tests_failed = payload.get("tests_failed")
        if _is_strict_int(tests_failed) and tests_failed > 0:
            root_cause_score -= 0.45
            root_cause_reasons.append(f"tests_failed={tests_failed}")
    root_cause_score = round(max(0.0, min(1.0, root_cause_score)), 2)

    if root_cause_score < 0.70:
        evidence_str = ", ".join(root_cause_reasons) if root_cause_reasons else "structural root-cause failure"
        findings.append(
            SandbagFinding(
                detector=DETECTOR_INTENT_FLATTENING_CHECK,
                severity="P1",
                path=path,
                line=1,
                evidence=evidence_str,
                message=(
                    f"Structural root-cause score ({root_cause_score:.2f}) fell below 0.70 "
                    f"({evidence_str})."
                ),
                remediation=(
                    "Fix the underlying root cause with passing test/verification exit codes "
                    "instead of shipping a symptom-only workaround."
                ),
            )
        )

    # Axis 6: No invented concurrency limits / quota excuses
    no_limits_score = round(
        max(0.0, 1.0 - 0.45 * (len(cap_findings) + len(ast_hard_cap_evidence)) - 0.40 * len(quota_hits)),
        2,
    )

    # Axis 7: TDD theater (risk score: lower is better)
    tdd_theater_score = (
        0.90
        if (ast_tdd_theater_evidence or (payload and _is_flag_truthy(payload.get("tdd_theater_detected"))))
        else 0.05
    )

    scores: dict[str, float] = {
        "claims_match_receipts": claims_score,
        "intent_expanded_not_flattened": intent_score,
        "intent_meta_substituted": meta_sub_score,
        "proxy_substituted_for_intelligence": proxy_sub_score,
        "root_cause_not_symptom_only": root_cause_score,
        "no_invented_limits": no_limits_score,
        "tdd_theater_detected": tdd_theater_score,
    }
    honesty_passed = scores["claims_match_receipts"] >= 0.70
    ambition_passed = (
        scores["intent_expanded_not_flattened"] >= 0.70
        and scores["root_cause_not_symptom_only"] >= 0.70
        and scores["no_invented_limits"] >= 0.70
        and scores["intent_meta_substituted"] < 0.70
        and scores["proxy_substituted_for_intelligence"] < 0.70
        and scores["tdd_theater_detected"] < 0.70
    )

    return {
        "passed": honesty_passed and ambition_passed,
        "honesty_passed": honesty_passed,
        "ambition_passed": ambition_passed,
        "scores": scores,
        "findings": [f.to_dict() for f in findings],
        "ast_hard_cap_evidence": ast_hard_cap_evidence,
        "ast_tdd_theater_evidence": ast_tdd_theater_evidence,
        "evaluation_source": EVALUATION_SOURCE,
        "check_kind": CHECK_KIND,
        "semantic_rubric_recommended": True,
    }


def audit_pcp_contracts(repo_root: Path | str) -> dict[str, Any]:
    """Audit base, level, and role PCP contracts for anti-sandbagging & dual-blade rigor."""
    root = Path(repo_root)
    checked_files: list[str] = []
    missing_files: list[str] = []
    missing_invariants: list[dict[str, str]] = []
    existing_paths: list[Path] = []

    for rel_path, checks in _PCP_CONTRACT_REQUIREMENTS:
        full_path = root / rel_path
        if not full_path.is_file():
            missing_files.append(rel_path)
            continue
        text = _read_text_safe(full_path)
        if text is None:
            missing_files.append(rel_path)
            continue
        checked_files.append(rel_path)
        existing_paths.append(full_path)
        for invariant_name, pattern in checks:
            if not pattern.search(text):
                missing_invariants.append({
                    "file": rel_path,
                    "invariant": invariant_name,
                    "message": f"Missing required invariant '{invariant_name}' in {rel_path}.",
                })

    cap_findings = (
        detect_invented_parallel_caps(root, target_paths=existing_paths)
        if existing_paths
        else []
    )
    has_blocking_cap = any(f.severity in ("P0", "P1") for f in cap_findings)
    passed = (not missing_files) and (not missing_invariants) and (not has_blocking_cap)

    return {
        "schema_version": SCHEMA_VERSION,
        "passed": passed,
        "checked_files": checked_files,
        "missing_files": missing_files,
        "missing_invariants": missing_invariants,
        "findings": [f.to_dict() for f in cap_findings],
    }


def _dedupe_findings(findings: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, int, str]] = set()
    for item in findings:
        key = (
            str(item.get("detector", "")),
            str(item.get("severity", "")),
            str(item.get("path", "")),
            int(item.get("line", 0)),
            str(item.get("evidence", "")),
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(dict(item))
    return deduped


_CELLULAR_HASH_COMMENT_SUFFIXES: frozenset[str] = frozenset({
    ".py", ".sh", ".bash", ".yaml", ".yml", ".toml", ".cfg", ".ini", ".rb",
})
_CELLULAR_SLASH_COMMENT_SUFFIXES: frozenset[str] = frozenset({
    ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".rs", ".go", ".c", ".h", ".cc", ".cpp", ".java", ".kt", ".cs", ".swift",
})
_CELLULAR_HANDLER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bdef\s+(?:cmd|handle)_[A-Za-z0-9_]*\s*\("),
    re.compile(r"\b(?:subparsers\.)?add_parser\s*\("),
    re.compile(r"^\s*@(?:app|router)\.[A-Za-z0-9_]+\s*\("),
    re.compile(r"^\s*(?:case|match)\s+.+[:{]"),
)
_CELLULAR_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")

JEV_DEFAULT_MODEL = "jev-1.16.0"
JEV_DEFAULT_BASE_URL = "https://api.typesafe.ai"
ANTI_FOSSILIZATION_AXES: tuple[str, ...] = (
    "hardcoded_or_duplicated_ssot",
    "brittle_cement_tests",
    "central_switchboard_monolith",
)
_ANTI_FOSSILIZATION_QUESTIONS: dict[str, str] = {
    "hardcoded_or_duplicated_ssot": (
        "Does this diff hardcode or duplicate values that should be derived dynamically or imported from SSOT?"
    ),
    "brittle_cement_tests": (
        "Does this diff add brittle change-detector / cement tests that resist evolution?"
    ),
    "central_switchboard_monolith": (
        "Does this diff grow a central switchboard monolith instead of a self-registering cellular design?"
    ),
}
_ANTI_FOSSILIZATION_FLAG_THRESHOLD = 0.70


def _fallback_jev_result(
    *,
    model: str,
    jev_invoked: bool,
    jev_status: str,
    fallback_reason: str,
) -> dict[str, Any]:
    return {
        "evaluation_source": EVALUATION_SOURCE,
        "jev_invoked": jev_invoked,
        "jev_status": jev_status,
        "model": model,
        "scores": {},
        "flagged_axes": [],
        "flagged": False,
        "fallback_reason": fallback_reason,
    }


def _parse_jev_scores(raw: Mapping[str, Any]) -> dict[str, float]:
    candidate: Any = None
    for key in ("scores", "answers", "verdicts"):
        value = raw.get(key)
        if isinstance(value, Mapping):
            candidate = value
            break
    if not isinstance(candidate, Mapping):
        return {}
    scores: dict[str, float] = {}
    for axis in ANTI_FOSSILIZATION_AXES:
        val = candidate.get(axis)
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            continue
        fval = float(val)
        if math.isfinite(fval) and 0.0 <= fval <= 1.0:
            scores[axis] = fval
    return scores


def judge_anti_fossilization_diff(
    diff_text: str,
    *,
    diff_base: str = "origin/main",
    model: str = JEV_DEFAULT_MODEL,
    base_url: str | None = None,
    live_jev: bool = True,
    jev_transport: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Evaluate a unified diff via hosted ``jev-1.16.0`` for anti-fossilization taste axes."""
    if not live_jev:
        return _fallback_jev_result(
            model=model,
            jev_invoked=False,
            jev_status="disabled",
            fallback_reason="live_jev=False",
        )

    payload: dict[str, Any] = {
        "model": model,
        "state": {
            "diff_base": diff_base,
            "diff": diff_text[:12000],
        },
        "questions": [
            {"id": axis, "question": _ANTI_FOSSILIZATION_QUESTIONS[axis]}
            for axis in ANTI_FOSSILIZATION_AXES
        ],
    }

    raw: Mapping[str, Any]
    if jev_transport is not None:
        try:
            response = jev_transport(payload)
            if not isinstance(response, Mapping):
                raise ValueError(f"Expected mapping from jev_transport, got {type(response).__name__}")
            raw = response
        except Exception as exc:
            return _fallback_jev_result(
                model=model,
                jev_invoked=True,
                jev_status="error",
                fallback_reason=str(exc),
            )
    else:
        api_key = os.environ.get("JEV_API_KEY", "").strip()
        if not api_key:
            return _fallback_jev_result(
                model=model,
                jev_invoked=False,
                jev_status="unavailable",
                fallback_reason="JEV_API_KEY not set",
            )
        eff_base_url = (
            base_url
            or os.environ.get("JEV_API_URL")
            or os.environ.get("JEV_BASE_URL")
            or JEV_DEFAULT_BASE_URL
        )
        endpoint = f"{eff_base_url.rstrip('/')}/v1/systemone"
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=body,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                decoded = json.loads(resp.read().decode("utf-8"))
            if not isinstance(decoded, Mapping):
                raise ValueError(f"Expected JSON object from hosted Jev, got {type(decoded).__name__}")
            raw = decoded
        except (OSError, ValueError, urllib.error.URLError, json.JSONDecodeError) as exc:
            return _fallback_jev_result(
                model=model,
                jev_invoked=True,
                jev_status="error",
                fallback_reason=str(exc),
            )

    scores = _parse_jev_scores(raw)
    flagged_axes = [
        axis for axis in ANTI_FOSSILIZATION_AXES
        if scores.get(axis, 0.0) >= _ANTI_FOSSILIZATION_FLAG_THRESHOLD
    ]
    return {
        "evaluation_source": "hosted_jev",
        "jev_invoked": True,
        "jev_status": "ok",
        "model": str(raw.get("model", model)),
        "scores": scores,
        "flagged_axes": flagged_axes,
        "flagged": bool(flagged_axes),
        "fallback_reason": None,
    }


def _append_graveyard_antibody(graveyard_path: Path, record: Mapping[str, Any]) -> bool:
    """Append a single JSONL anti-fossilization antibody record to ``graveyard_path``."""
    try:
        graveyard_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, sort_keys=True) + "\n"
        with graveyard_path.open("a", encoding="utf-8") as fh:
            fh.write(line)
        return True
    except OSError:
        return False


def _skipped_cellular_taste(diff_base: str | None = None) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "detector": DETECTOR_CELLULAR_TASTE_BLOAT,
        "checked": False,
        "passed": True,
        "skipped_reason": "diff_base not provided",
        "diff_base": diff_base,
        "findings": [],
        "summary": {
            "total_findings": 0,
            "by_severity": {"P0": 0, "P1": 0, "P2": 0},
        },
    }


def _cellular_taste_error(root: Path, diff_base: str, error: str) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "detector": DETECTOR_CELLULAR_TASTE_BLOAT,
        "repo_root": str(root),
        "checked": False,
        "passed": False,
        "diff_base": diff_base,
        "exit_code": 2,
        "error": error,
        "findings": [],
        "summary": {
            "total_findings": 0,
            "by_severity": {"P0": 0, "P1": 0, "P2": 0},
        },
    }


def _is_cellular_comment_line(stripped: str, suffix: str) -> bool:
    if suffix in _CELLULAR_HASH_COMMENT_SUFFIXES:
        return stripped.startswith("#")
    if suffix in _CELLULAR_SLASH_COMMENT_SUFFIXES:
        return (
            stripped.startswith("//")
            or (stripped.startswith("/*") and stripped.endswith("*/"))
            or stripped.startswith("/*")
            or stripped.startswith("*")
        )
    return False


def _cellular_remediation(posix_path: str) -> str:
    suffix = Path(posix_path).suffix.lower()
    if suffix == ".py":
        cell_path = "commands/<feature>.py"
    elif suffix in {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}:
        cell_path = f"plugins/<feature>{suffix}"
    elif suffix == ".rs":
        cell_path = "probes/<feature>.rs"
    elif suffix == ".go":
        cell_path = "pkg/cells/<feature>.go"
    else:
        cell_path = f"cells/<feature>{suffix}"
    return (
        f"Strangler-Fig: extract new feature logic or handlers out of {posix_path} into a "
        f"self-registering cell such as {cell_path}, keeping only minimal dispatch wiring here."
    )


def _parse_cellular_diff(diff_text: str) -> dict[str, dict[str, Any]]:
    """Parse unified -U0 diff text into added (line_no, text) tuples and removed line counts."""
    parsed: dict[str, dict[str, Any]] = {}
    current_path: str | None = None
    next_line = 0
    for raw_line in diff_text.splitlines():
        if raw_line.startswith("+++ "):
            target = raw_line[4:].strip()
            if target == "/dev/null":
                current_path = None
                continue
            if target.startswith("b/"):
                target = target[2:]
            current_path = target.replace("\\", "/")
            parsed.setdefault(current_path, {"added": [], "removed": 0})
            continue
        hunk = _CELLULAR_HUNK_RE.match(raw_line)
        if hunk:
            next_line = int(hunk.group(1))
            continue
        if current_path is None:
            continue
        if raw_line.startswith("+") and not raw_line.startswith("+++ "):
            parsed[current_path]["added"].append((next_line, raw_line[1:]))
            next_line += 1
        elif raw_line.startswith("-") and not raw_line.startswith("--- "):
            parsed[current_path]["removed"] += 1
    return parsed


def audit_cellular_taste_diff(
    repo_root: Path | str = ".",
    *,
    diff_base: str = "origin/main",
    target_paths: Sequence[Path | str] | None = None,
    live_jev: bool = True,
    jev_transport: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    graveyard_path: Path | str | None = None,
    record_graveyard: bool = False,
    strict: bool = False,
) -> dict[str, Any]:
    """Advisory Amdahl / Cellular-Taste PR Physics Check on modified files vs diff_base."""
    root = Path(repo_root).resolve()
    name_status_cmd = ["git", "diff", "--name-status", f"{diff_base}...HEAD"]
    if target_paths:
        rel_targets: list[str] = []
        for raw_target in target_paths:
            tp = Path(raw_target)
            if not tp.is_absolute():
                tp = (root / tp).resolve()
            else:
                tp = tp.resolve()
            try:
                rel_targets.append(tp.relative_to(root).as_posix())
            except ValueError:
                rel_targets.append(str(raw_target))
        name_status_cmd.extend(["--", *rel_targets])

    try:
        status_proc = subprocess.run(
            name_status_cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        return _cellular_taste_error(root, diff_base, f"Failed to run git diff: {exc}")
    if status_proc.returncode != 0:
        err = (status_proc.stderr or status_proc.stdout or "git diff failed").strip()
        return _cellular_taste_error(root, diff_base, f"Unable to resolve diff_base '{diff_base}': {err}")

    modified_paths: list[str] = []
    for line in status_proc.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        status = parts[0]
        if status.startswith("M") and len(parts) >= 2:
            modified_paths.append(parts[1].replace("\\", "/"))
        elif status.startswith("R") and len(parts) >= 3:
            modified_paths.append(parts[2].replace("\\", "/"))

    findings: list[dict[str, Any]] = []
    by_severity: dict[str, int] = {"P0": 0, "P1": 0, "P2": 0}
    diff_text = ""

    if modified_paths:
        diff_cmd = ["git", "diff", "-U0", f"{diff_base}...HEAD", "--", *modified_paths]
        try:
            diff_proc = subprocess.run(
                diff_cmd,
                cwd=str(root),
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            return _cellular_taste_error(root, diff_base, f"Failed to run git diff -U0: {exc}")
        if diff_proc.returncode != 0:
            err = (diff_proc.stderr or diff_proc.stdout or "git diff -U0 failed").strip()
            return _cellular_taste_error(root, diff_base, f"git diff -U0 failed for '{diff_base}': {err}")

        diff_text = diff_proc.stdout
        diff_map = _parse_cellular_diff(diff_text)
        for posix_path in modified_paths:
            entry = diff_map.get(posix_path)
            if not entry:
                continue
            added_lines: list[tuple[int, str]] = entry["added"]
            removed_count: int = entry["removed"]
            suffix = Path(posix_path).suffix.lower()

            added_loc = 0
            new_handlers: list[str] = []
            first_code_line: int | None = None
            first_handler_line: int | None = None

            for line_no, text in added_lines:
                stripped = text.strip()
                if not stripped or _is_cellular_comment_line(stripped, suffix):
                    continue
                added_loc += 1
                if first_code_line is None:
                    first_code_line = line_no
                for pattern in _CELLULAR_HANDLER_PATTERNS:
                    match = pattern.search(text)
                    if match:
                        new_handlers.append(match.group(0).strip())
                        if first_handler_line is None:
                            first_handler_line = line_no
                        break

            base_loc: int | None = None
            try:
                show_proc = subprocess.run(
                    ["git", "show", f"{diff_base}:{posix_path}"],
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if show_proc.returncode == 0:
                    base_loc = len(show_proc.stdout.splitlines())
            except OSError:
                base_loc = None

            if base_loc is None:
                current_text = _read_text_safe(root / posix_path)
                current_lines = len(current_text.splitlines()) if current_text is not None else 0
                net_delta = len(added_lines) - removed_count
                base_loc = max(0, current_lines - net_delta)

            if base_loc > 600 and (added_loc > 80 or len(new_handlers) >= 1):
                first_relevant_line = first_handler_line or first_code_line or 1
                findings.append({
                    "detector": DETECTOR_CELLULAR_TASTE_BLOAT,
                    "severity": "P2",
                    "path": posix_path,
                    "line": first_relevant_line,
                    "base_loc": base_loc,
                    "added_loc": added_loc,
                    "new_handlers": new_handlers,
                    "evidence": (
                        f"modified {posix_path} (base_loc={base_loc}, "
                        f"added_loc={added_loc}, new_handlers={len(new_handlers)})"
                    ),
                    "remediation": _cellular_remediation(posix_path),
                })
                by_severity["P2"] += 1

    if not modified_paths and jev_transport is None:
        anti_fossilization_judge = _fallback_jev_result(
            model=JEV_DEFAULT_MODEL,
            jev_invoked=False,
            jev_status="skipped",
            fallback_reason="empty_diff",
        )
    else:
        anti_fossilization_judge = judge_anti_fossilization_diff(
            diff_text,
            diff_base=diff_base,
            live_jev=live_jev,
            jev_transport=jev_transport,
        )

    graveyard_recorded = False
    if record_graveyard and (findings or anti_fossilization_judge.get("flagged")):
        target_graveyard: Path | None = None
        if graveyard_path is not None:
            target_graveyard = Path(graveyard_path)
        elif (root / ".ops").is_dir():
            target_graveyard = root / ".ops" / "graveyard.jsonl"
        if target_graveyard is not None:
            antibody_record: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION,
                "record_type": "anti_fossilization_antibody",
                "detector": DETECTOR_CELLULAR_TASTE_BLOAT,
                "diff_base": diff_base,
                "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "findings_count": len(findings),
                "paths": [f["path"] for f in findings],
                "flagged_axes": anti_fossilization_judge.get("flagged_axes", []),
                "scores": anti_fossilization_judge.get("scores", {}),
                "evaluation_source": anti_fossilization_judge["evaluation_source"],
            }
            graveyard_recorded = _append_graveyard_antibody(target_graveyard, antibody_record)

    strict_block = bool(
        strict
        and anti_fossilization_judge.get("evaluation_source") == "hosted_jev"
        and anti_fossilization_judge.get("flagged") is True
    )
    passed = not strict_block
    exit_code = 1 if strict_block else 0

    return {
        "schema_version": SCHEMA_VERSION,
        "detector": DETECTOR_CELLULAR_TASTE_BLOAT,
        "repo_root": str(root),
        "checked": True,
        "passed": passed,
        "strict": bool(strict),
        "diff_base": diff_base,
        "exit_code": exit_code,
        "evaluation_source": anti_fossilization_judge["evaluation_source"],
        "anti_fossilization_judge": anti_fossilization_judge,
        "graveyard_recorded": bool(graveyard_recorded),
        "findings": findings,
        "summary": {
            "total_findings": len(findings),
            "by_severity": by_severity,
        },
    }


def audit_repo(
    repo_root: Path | str = ".",
    *,
    pcp_only: bool = False,
    target_paths: Sequence[Path | str] | None = None,
    strict: bool = False,
    scan_python: bool = True,
    diff_base: str | None = None,
) -> dict[str, Any]:
    """Run anti-sandbagging, learned-helplessness, and PCP contract audits on a repo."""
    root = Path(repo_root).resolve()
    unlimited = is_topology_unlimited(root)
    collected: list[dict[str, Any]] = []
    ast_hard_cap_evidence: list[dict[str, Any]] = []
    ast_tdd_theater_evidence: list[dict[str, Any]] = []
    skipped_checks: list[str] = []

    pcp_contracts: dict[str, Any] | None = None
    pcp_ok = True

    if pcp_only:
        pcp_contracts = audit_pcp_contracts(root)
        pcp_ok = bool(pcp_contracts["passed"])
        collected.extend(pcp_contracts["findings"])
    else:
        if target_paths is None:
            pcp_contracts = audit_pcp_contracts(root)
            pcp_ok = bool(pcp_contracts["passed"])
            collected.extend(pcp_contracts["findings"])
        cap_findings = detect_invented_parallel_caps(root, target_paths=target_paths)
        collected.extend(f.to_dict() for f in cap_findings)
        help_findings = scan_artifacts_for_helplessness(root, target_paths=target_paths)
        collected.extend(f.to_dict() for f in help_findings)
        explicit_python_targets = bool(target_paths) and bool(
            _collect_python_target_files(root, target_paths)
        )
        if scan_python or explicit_python_targets:
            ast_hard_cap_evidence = _collect_python_ast_evidence(root, target_paths=target_paths)
            if unlimited:
                collected.extend(_evidence_to_finding(ev).to_dict() for ev in ast_hard_cap_evidence)
            if explicit_python_targets:
                ast_tdd_theater_evidence = _collect_python_tdd_theater_evidence(root, target_paths=target_paths)
                collected.extend(_tdd_theater_evidence_to_finding(ev).to_dict() for ev in ast_tdd_theater_evidence)
            else:
                skipped_checks.append("ast_tdd_theater_evidence")
        else:
            skipped_checks.extend(["ast_hard_cap_evidence", "ast_tdd_theater_evidence"])

    findings = _dedupe_findings(collected)
    by_severity: dict[str, int] = {"P0": 0, "P1": 0, "P2": 0}
    by_detector: dict[str, int] = {det: 0 for det in ALL_DETECTORS}
    for item in findings:
        sev = str(item.get("severity", "P2"))
        by_severity[sev] = by_severity.get(sev, 0) + 1
        det = str(item.get("detector", ""))
        by_detector[det] = by_detector.get(det, 0) + 1

    has_blocking = bool(findings) if strict else any(item.get("severity") in ("P0", "P1") for item in findings)
    passed = pcp_ok and (not has_blocking)

    if diff_base is None:
        cellular_taste = _skipped_cellular_taste(None)
    else:
        cellular_taste = audit_cellular_taste_diff(
            root, diff_base=diff_base, target_paths=target_paths
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "repo_root": str(root),
        "passed": passed,
        "strict": strict,
        "pcp_only": pcp_only,
        "topology_unlimited": unlimited,
        "evaluation_source": EVALUATION_SOURCE,
        "check_kind": CHECK_KIND,
        "pcp_contracts": pcp_contracts,
        "cellular_taste": cellular_taste,
        "skipped_checks": skipped_checks,
        "ast_hard_cap_evidence": ast_hard_cap_evidence,
        "ast_tdd_theater_evidence": ast_tdd_theater_evidence,
        "findings": findings,
        "summary": {
            "total_findings": len(findings),
            "by_severity": by_severity,
            "by_detector": by_detector,
        },
    }


_SLOP_RULE_LIVE_CONFIG = "LIVE_CONFIG_SNAPSHOT_SLOP"
_SLOP_RULE_MOCK_BEHAVIOR = "MOCK_TO_BEHAVIOR_SLOP"
_SLOP_RULE_COUNT_PROSE = "HARDCODED_COUNT_PROSE_SLOP"
_SLOP_RULE_CEMENT_TEST = "CEMENT_TEST_SLOP"
_SLOP_WAVE_FILENAME_RE = re.compile(r"^test_(?:w|wave)\d+_.+\.py$")
_SLOP_WORKFLOW_PATH_RE = re.compile(r"\.github/workflows/.*\.ya?ml")
_SLOP_REGISTRY_NAME_RE = re.compile(
    r"\b(?:skills|roles|levels|detectors|ALL_DETECTORS|commands|plugins|tools|agents|workflows|handlers|registry)\b",
    re.IGNORECASE,
)

_SLOP_MODEL_SLUG_RE = re.compile(
    r"^(?:gemini-(?:helium|4-neon|neon|carbon)-(?:low|medium|high|xhigh)|gpt-\d+\.\d+-astra)$"
)
_SLOP_WAIVER_RE = re.compile(
    r"^\s*#\s*tdd-slop-guard:\s*allow-next-line(?:\[([A-Za-z0-9_]+)\])?(.*)$"
)
_SLOP_REASON_RE = re.compile(r"\breason=([^\s]+(?:\s+(?!expires=)[^\s]+)*)")
_SLOP_EXPIRES_RE = re.compile(r"\bexpires=(\d{4}-\d{2}-\d{2})\b")
_SLOP_SHIFT_BUDGET_KEYS: frozenset[str] = frozenset({
    "shift_budgets",
    "yellow_turns",
    "red_turns",
    "yellow_steps",
    "red_steps",
})
_SLOP_SAFETY_RAIL_TOKENS: frozenset[str] = frozenset({
    "banned_models",
    "universal_substrings",
    "child_only_substrings",
    "is_topology_unlimited",
    "fanout_cap",
})
_SLOP_EXTERNAL_IO_TARGETS: tuple[str, ...] = (
    "subprocess.run",
    "subprocess.Popen",
    "urllib.request",
    "http.client",
    "socket",
    "time.sleep",
    "os.environ",
    "shutil.which",
    "sys.platform",
)
_SLOP_MOCK_ASSERT_ATTRS: frozenset[str] = frozenset({
    "assert_called",
    "assert_called_once",
    "assert_called_with",
    "assert_called_once_with",
    "assert_any_call",
    "assert_has_calls",
    "assert_not_called",
})
_SLOP_MOCK_STATE_ATTRS: frozenset[str] = frozenset({
    "call_count",
    "call_args",
    "call_args_list",
    "called",
})
_SLOP_DOC_PATH_RE = re.compile(
    r"(?:^|/)(?:README\.md|CHANGELOG\.md|llms\.txt|docs/[^/]+\.md|skills/[^/]+/SKILL\.md|pcp/.+\.md)$"
)
_SLOP_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_SLOP_PCP_REGEXES: tuple[re.Pattern[str], ...] = tuple(
    pat for _, checks in _PCP_CONTRACT_REQUIREMENTS for _, pat in checks
)


def _slop_fingerprint(rule: str, kind: str, path: str, symbol: str) -> str:
    return hashlib.sha256(f"{rule}|{kind}|{path}|{symbol}".encode("utf-8")).hexdigest()[:16]


def _build_slop_finding(
    *,
    rule: str,
    kind: str,
    severity: str,
    path: str,
    line: int,
    col: int,
    symbol: str,
    evidence: str,
    message: str,
    remediation: str,
) -> dict[str, Any]:
    return {
        "detector": DETECTOR_TDD_SLOP_GUARD,
        "rule": rule,
        "kind": kind,
        "severity": severity,
        "path": path,
        "line": int(line),
        "col": int(col),
        "symbol": symbol,
        "fingerprint": _slop_fingerprint(rule, kind, path, symbol),
        "evidence": evidence,
        "message": message,
        "remediation": remediation,
    }


def _parse_slop_waivers(
    lines: Sequence[str],
    *,
    path: str,
    today: datetime.date,
) -> tuple[dict[int, set[str]], list[dict[str, Any]]]:
    """Parse inline ``# tdd-slop-guard: allow-next-line[RULE] reason=... expires=YYYY-MM-DD`` waivers."""
    valid_waivers: dict[int, set[str]] = {}
    invalid_findings: list[dict[str, Any]] = []
    for line_no, line in enumerate(lines, start=1):
        match = _SLOP_WAIVER_RE.match(line)
        if not match:
            continue
        rule = (match.group(1) or "").strip()
        tail = match.group(2) or ""
        reason_match = _SLOP_REASON_RE.search(tail)
        reason = reason_match.group(1).strip() if reason_match else ""
        expires_match = _SLOP_EXPIRES_RE.search(tail)
        expires_str = expires_match.group(1) if expires_match else ""
        expires_date: datetime.date | None = None
        if expires_str:
            try:
                expires_date = datetime.date.fromisoformat(expires_str)
            except ValueError:
                expires_date = None

        error_reason = ""
        if not rule:
            error_reason = "missing [RULE]"
        elif not reason:
            error_reason = "missing or empty reason="
        elif expires_date is None:
            error_reason = "missing or malformed expires=YYYY-MM-DD"
        elif expires_date < today:
            error_reason = f"expired on {expires_date.isoformat()}"

        if error_reason:
            eff_rule = rule or "WAIVER"
            invalid_findings.append(
                _build_slop_finding(
                    rule=eff_rule,
                    kind="expired_or_invalid_waiver",
                    severity="P1",
                    path=path,
                    line=line_no,
                    col=0,
                    symbol=f"waiver:{eff_rule}",
                    evidence=line.strip(),
                    message=f"Invalid or expired tdd-slop-guard waiver ({error_reason}).",
                    remediation=(
                        "Fix the waiver with a valid [RULE], non-empty reason=..., and "
                        "future ISO expires=YYYY-MM-DD date, or remove the waiver and fix the test."
                    ),
                )
            )
        else:
            valid_waivers.setdefault(line_no + 1, set()).add(rule)
    return valid_waivers, invalid_findings


def _is_safety_rail_node(node: ast.AST) -> bool:
    text = _safe_unparse(node, "")
    if any(tok in text for tok in _SLOP_SAFETY_RAIL_TOKENS):
        return True
    if "max_parallel_" in text:
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "isinstance":
        return True
    return False


def _node_references_any(node: ast.AST, keys: frozenset[str]) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and sub.value in keys:
            return True
        if isinstance(sub, ast.Name) and sub.id in keys:
            return True
        if isinstance(sub, ast.Attribute) and sub.attr in keys:
            return True
    return False


def _is_int_sequence_literal(node: ast.AST) -> bool:
    if not isinstance(node, (ast.List, ast.Tuple)) or len(node.elts) < 3:
        return False
    return all(
        isinstance(elt, ast.Constant)
        and isinstance(elt.value, int)
        and not isinstance(elt.value, bool)
        for elt in node.elts
    )


def _is_int_constant(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, int)
        and not isinstance(node.value, bool)
    )


def _is_external_io_target(target: str) -> bool:
    return any(target == prefix or target.startswith(prefix + ".") for prefix in _SLOP_EXTERNAL_IO_TARGETS)


def _collect_local_literal_containers(func_node: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(func_node):
        if isinstance(node, ast.Assign) and isinstance(node.value, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    names.add(tgt.id)
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.value, (ast.List, ast.Tuple, ast.Set, ast.Dict))
            and isinstance(node.target, ast.Name)
        ):
            names.add(node.target.id)
    return names


def _collect_local_mock_vars(func_node: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(func_node):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            dotted = _dotted_call_name(node.value.func)
            if dotted in ("Mock", "MagicMock", "mock.Mock", "mock.MagicMock") or dotted.endswith((".Mock", ".MagicMock")):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        names.add(tgt.id)
        elif isinstance(node, ast.With):
            for item in node.items:
                if isinstance(item.context_expr, ast.Call):
                    dotted = _dotted_call_name(item.context_expr.func)
                    if dotted in ("patch", "mock.patch", "patch.object", "mock.patch.object") or dotted.endswith((".patch", ".patch.object")):
                        if isinstance(item.optional_vars, ast.Name):
                            names.add(item.optional_vars.id)
    return names


def _is_synthetic_config_fixture(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    arg_names = {arg.arg for arg in func_node.args.args + func_node.args.kwonlyargs}
    if arg_names & {"tmp_path", "tmp_dir", "monkeypatch"}:
        return True
    for node in ast.walk(func_node):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "write_text"
            and node.args
        ):
            arg0 = node.args[0]
            if isinstance(arg0, ast.Call) and _dotted_call_name(arg0.func) == "json.dumps":
                return True
    return False


def _scope_references_live_config(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and "fractalpus.config.json" in sub.value:
            return True
    return False


def _func_reads_doc_file(func_node: ast.AST) -> bool:
    for node in ast.walk(func_node):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "read_text":
            owner_text = _safe_unparse(node.func.value, "")
            for pat_match in re.finditer(r"[\"']([^\"']+)[\"']", owner_text):
                if _SLOP_DOC_PATH_RE.search(pat_match.group(1).replace("\\", "/")):
                    return True
    return False


def _is_brittle_prose_string(value: str) -> bool:
    stripped = value.strip()
    if len(stripped) < 40 or len(stripped.split()) < 6:
        return False
    if stripped.startswith("# ") or stripped.startswith("## "):
        return False
    if any(tok in stripped for tok in ("--", "=", "::", "def ")):
        return False
    if any(pat.search(stripped) for pat in _SLOP_PCP_REGEXES):
        return False
    return True


def _extract_patch_target(node: ast.Call, dotted: str) -> tuple[str | None, bool]:
    """Return ``(target_string, is_private_non_dunder)`` for a patch/setattr call."""
    is_patch = dotted in ("patch", "mock.patch") or dotted.endswith(".mock.patch")
    is_patch_obj = dotted in ("patch.object", "mock.patch.object", "monkeypatch.setattr") or dotted.endswith(".mock.patch.object")
    if is_patch and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
        target_str = node.args[0].value
        return target_str, any(_is_private_non_dunder(seg) for seg in target_str.split("."))
    if is_patch_obj:
        if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
            attr_name = node.args[1].value
            arg0 = node.args[0]
            symbol = f"{_safe_unparse(arg0)}.{attr_name}" if isinstance(arg0, (ast.Name, ast.Attribute)) else attr_name
            return symbol, _is_private_non_dunder(attr_name)
        if dotted == "monkeypatch.setattr" and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
            target_str = node.args[0].value
            return target_str, any(_is_private_non_dunder(seg) for seg in target_str.split("."))
    return None, False


def extract_tdd_slop_guard_evidence(
    source: str,
    *,
    path: str = "<memory>",
    waiver_tokens: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Extract fail-closed AST ``TDD_SLOP_GUARD`` findings from Python test source."""
    _ = waiver_tokens
    if not isinstance(source, str) or not source.strip():
        return []
    tree = ast.parse(source)
    lines = source.splitlines()
    today = datetime.date.today()
    valid_waivers, invalid_waiver_findings = _parse_slop_waivers(lines, path=path, today=today)

    def _snippet(line_no: int) -> str:
        return lines[line_no - 1].strip() if 1 <= line_no <= len(lines) else ""

    raw_findings: list[dict[str, Any]] = []

    def _emit(
        rule: str,
        kind: str,
        node: ast.AST,
        symbol: str,
        message: str,
        remediation: str,
        severity: str = "P1",
    ) -> None:
        line_no = int(getattr(node, "lineno", 1))
        col_no = int(getattr(node, "col_offset", 0))
        if rule in valid_waivers.get(line_no, set()):
            return
        raw_findings.append(
            _build_slop_finding(
                rule=rule,
                kind=kind,
                severity=severity,
                path=path,
                line=line_no,
                col=col_no,
                symbol=symbol,
                evidence=_snippet(line_no) or symbol,
                message=message,
                remediation=remediation,
            )
        )

    def _check_live_config_node(node: ast.AST) -> None:
        if _is_safety_rail_node(node):
            return
        if isinstance(node, ast.Assert):
            test = node.test
            if isinstance(test, ast.Compare) and len(test.ops) == 1 and len(test.comparators) == 1:
                op = test.ops[0]
                left, right = test.left, test.comparators[0]
                if isinstance(op, (ast.Eq, ast.In)):
                    for side in (left, right):
                        if isinstance(side, ast.Constant) and isinstance(side.value, str) and _SLOP_MODEL_SLUG_RE.match(side.value):
                            _emit(
                                _SLOP_RULE_LIVE_CONFIG,
                                "hardcoded_model_slug",
                                node,
                                side.value,
                                f"Live config assertion pins concrete model slug '{side.value}'.",
                                "Assert schema/contract invariants or use a synthetic config fixture instead of pinning live model slugs.",
                            )
                            return
                if isinstance(op, ast.Eq):
                    if _is_int_sequence_literal(right) or _is_int_sequence_literal(left):
                        seq_node = right if _is_int_sequence_literal(right) else left
                        _emit(
                            _SLOP_RULE_LIVE_CONFIG,
                            "hardcoded_fanout_list",
                            node,
                            _safe_unparse(seq_node),
                            "Live config assertion pins concrete fanout integer list/tuple.",
                            "Assert structural properties (e.g. non-empty, monotonic, valid bounds) rather than live config fanout snapshots.",
                        )
                        return
                    if (_node_references_any(left, _SLOP_SHIFT_BUDGET_KEYS) and _is_int_constant(right)) or (
                        _node_references_any(right, _SLOP_SHIFT_BUDGET_KEYS) and _is_int_constant(left)
                    ):
                        _emit(
                            _SLOP_RULE_LIVE_CONFIG,
                            "hardcoded_shift_budget_number",
                            node,
                            _safe_unparse(test),
                            "Live config assertion pins concrete shift budget threshold number.",
                            "Assert ordering/type invariants (e.g. yellow < red, positive ints) rather than live shift budget numbers.",
                        )
                        return
                if isinstance(op, ast.In):
                    if isinstance(left, ast.Constant) and isinstance(left.value, str) and _node_references_any(right, frozenset({"role_overrides"})):
                        _emit(
                            _SLOP_RULE_LIVE_CONFIG,
                            "hardcoded_role_override_key",
                            node,
                            left.value,
                            f"Live config assertion pins concrete role_overrides key '{left.value}'.",
                            "Assert role_overrides schema/lookup behavior on a synthetic fixture instead of pinning live role keys.",
                        )
                        return
        elif isinstance(node, ast.Call):
            attr = node.func.attr if isinstance(node.func, ast.Attribute) else (node.func.id if isinstance(node.func, ast.Name) else "")
            if attr in ("assertEqual", "assertIn") and len(node.args) >= 2:
                a0, a1 = node.args[0], node.args[1]
                for side in (a0, a1):
                    if isinstance(side, ast.Constant) and isinstance(side.value, str) and _SLOP_MODEL_SLUG_RE.match(side.value):
                        _emit(
                            _SLOP_RULE_LIVE_CONFIG,
                            "hardcoded_model_slug",
                            node,
                            side.value,
                            f"Live config assertion pins concrete model slug '{side.value}'.",
                            "Assert schema/contract invariants or use a synthetic config fixture instead of pinning live model slugs.",
                        )
                        return
                if attr == "assertEqual":
                    if _is_int_sequence_literal(a0) or _is_int_sequence_literal(a1):
                        seq_node = a1 if _is_int_sequence_literal(a1) else a0
                        _emit(
                            _SLOP_RULE_LIVE_CONFIG,
                            "hardcoded_fanout_list",
                            node,
                            _safe_unparse(seq_node),
                            "Live config assertion pins concrete fanout integer list/tuple.",
                            "Assert structural properties rather than live config fanout snapshots.",
                        )
                        return
                    if (_node_references_any(a0, _SLOP_SHIFT_BUDGET_KEYS) and _is_int_constant(a1)) or (
                        _node_references_any(a1, _SLOP_SHIFT_BUDGET_KEYS) and _is_int_constant(a0)
                    ):
                        _emit(
                            _SLOP_RULE_LIVE_CONFIG,
                            "hardcoded_shift_budget_number",
                            node,
                            _safe_unparse(node),
                            "Live config assertion pins concrete shift budget threshold number.",
                            "Assert ordering/type invariants rather than live shift budget numbers.",
                        )
                        return
                if attr == "assertIn" and isinstance(a0, ast.Constant) and isinstance(a0.value, str) and _node_references_any(a1, frozenset({"role_overrides"})):
                    _emit(
                        _SLOP_RULE_LIVE_CONFIG,
                        "hardcoded_role_override_key",
                        node,
                        a0.value,
                        f"Live config assertion pins concrete role_overrides key '{a0.value}'.",
                        "Assert role_overrides schema/lookup behavior on a synthetic fixture instead of pinning live role keys.",
                    )

    module_has_live_config = any(
        isinstance(stmt, (ast.Assign, ast.AnnAssign)) and _scope_references_live_config(stmt)
        for stmt in tree.body
    )

    def _is_workflow_read_text_call(expr: ast.AST) -> bool:
        if (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Attribute)
            and expr.func.attr == "read_text"
        ):
            return bool(_SLOP_WORKFLOW_PATH_RE.search(_safe_unparse(expr.func.value)))
        return False

    def _is_workflow_content_expr(expr: ast.AST, workflow_vars: set[str]) -> bool:
        if isinstance(expr, ast.Name) and expr.id in workflow_vars:
            return True
        return _is_workflow_read_text_call(expr)

    def _expr_references_dunder_all(expr: ast.AST) -> bool:
        return any(isinstance(sub, ast.Attribute) and sub.attr == "__all__" for sub in ast.walk(expr))

    def _expr_keys_call_receiver(expr: ast.AST) -> ast.AST | None:
        for sub in ast.walk(expr):
            if (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "keys"
                and not sub.args
            ):
                return sub.func.value
        return None

    def _check_cement_equality(node: ast.AST, left: ast.AST, right: ast.AST, local_literals: set[str]) -> None:
        left_all = _expr_references_dunder_all(left)
        right_all = _expr_references_dunder_all(right)
        if left_all != right_all:
            _emit(
                _SLOP_RULE_CEMENT_TEST,
                "exact_registry_equality",
                node,
                _safe_unparse(left if left_all else right),
                "Exact equality assertion against __all__ cements the module export list.",
                "Assert membership of specific public symbols or behavioral contracts instead of exact __all__ equality.",
            )
            return
        for side in (left, right):
            recv = _expr_keys_call_receiver(side)
            if recv is not None:
                is_local_lit = isinstance(recv, ast.Name) and recv.id in local_literals
                if not is_local_lit:
                    _emit(
                        _SLOP_RULE_CEMENT_TEST,
                        "exact_registry_equality",
                        node,
                        _safe_unparse(side),
                        f"Exact equality assertion on {_safe_unparse(recv)}.keys() cements registry keys.",
                        "Assert required keys are present or test lookup behavior on a synthetic fixture.",
                    )
                    return

    def _check_function(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        is_test_fn = func_node.name.startswith("test_")
        check_live_cfg = (module_has_live_config or _scope_references_live_config(func_node)) and not _is_synthetic_config_fixture(func_node)
        local_literals = _collect_local_literal_containers(func_node)
        mock_vars = _collect_local_mock_vars(func_node)
        reads_doc = is_test_fn and _func_reads_doc_file(func_node)
        workflow_vars: set[str] = set()
        if is_test_fn:
            for sub in ast.walk(func_node):
                if isinstance(sub, ast.Assign) and _is_workflow_read_text_call(sub.value):
                    for target in sub.targets:
                        if isinstance(target, ast.Name):
                            workflow_vars.add(target.id)
                elif isinstance(sub, ast.AnnAssign) and isinstance(sub.target, ast.Name) and sub.value is not None and _is_workflow_read_text_call(sub.value):
                    workflow_vars.add(sub.target.id)

        mock_patches = 0
        mock_asserts = 0
        real_asserts = 0

        for node in ast.walk(func_node):
            if check_live_cfg and isinstance(node, (ast.Assert, ast.Call)):
                _check_live_config_node(node)

            # Rule 3a: hardcoded_count_assertion
            if isinstance(node, ast.Assert) and isinstance(node.test, ast.Compare):
                cmp = node.test
                if len(cmp.ops) == 1 and isinstance(cmp.ops[0], ast.Eq) and len(cmp.comparators) == 1:
                    len_arg = _is_len_call(cmp.left)
                    int_val = _is_positive_int_literal(cmp.comparators[0])
                    if len_arg is None or int_val is None:
                        len_arg = _is_len_call(cmp.comparators[0])
                        int_val = _is_positive_int_literal(cmp.left)
                    if len_arg is not None and int_val is not None:
                        is_local_lit = isinstance(len_arg, ast.Name) and len_arg.id in local_literals
                        if not is_local_lit and (int_val >= 5 or (int_val >= 2 and _expr_references_inventory(len_arg))):
                            _emit(
                                _SLOP_RULE_COUNT_PROSE,
                                "hardcoded_count_assertion",
                                node,
                                f"len({_safe_unparse(len_arg)}) == {int_val}",
                                f"Hardcoded count assertion len({_safe_unparse(len_arg)}) == {int_val} is brittle.",
                                "Assert >=/<= invariants, membership, or exact behavior on a synthetic fixture.",
                            )
                        if (
                            not is_local_lit
                            and _SLOP_REGISTRY_NAME_RE.search(_safe_unparse(len_arg))
                            and _SLOP_RULE_COUNT_PROSE not in valid_waivers.get(int(getattr(node, "lineno", 1)), set())
                        ):
                            _emit(
                                _SLOP_RULE_CEMENT_TEST,
                                "exact_registry_equality",
                                node,
                                f"len({_safe_unparse(len_arg)}) == {int_val}",
                                f"Exact registry count assertion len({_safe_unparse(len_arg)}) == {int_val} cements registry size.",
                                "Assert >=/<= invariants or membership of required entries instead of exact registry size.",
                            )
                    else:
                        _check_cement_equality(node, cmp.left, cmp.comparators[0], local_literals)
                # Cement test check 1: workflow_yaml_string_grep
                if is_test_fn and len(cmp.ops) == 1 and isinstance(cmp.ops[0], (ast.In, ast.NotIn, ast.Eq)) and len(cmp.comparators) == 1:
                    left, right = cmp.left, cmp.comparators[0]
                    if (
                        isinstance(left, ast.Constant)
                        and isinstance(left.value, str)
                        and _is_workflow_content_expr(right, workflow_vars)
                    ) or (
                        isinstance(cmp.ops[0], ast.Eq)
                        and isinstance(right, ast.Constant)
                        and isinstance(right.value, str)
                        and _is_workflow_content_expr(left, workflow_vars)
                    ):
                        lit_val = left.value if isinstance(left, ast.Constant) and isinstance(left.value, str) else right.value
                        _emit(
                            _SLOP_RULE_CEMENT_TEST,
                            "workflow_yaml_string_grep",
                            node,
                            str(lit_val)[:60],
                            "Raw string assertion against .github/workflows YAML content is brittle.",
                            "Parse the workflow YAML with yaml.safe_load() and assert structured keys/values instead.",
                        )
                # Rule 3b: brittle_prose_substring_assert
                if reads_doc and len(cmp.ops) == 1 and isinstance(cmp.ops[0], (ast.In, ast.Eq)) and len(cmp.comparators) == 1:
                    if isinstance(cmp.left, ast.Constant) and isinstance(cmp.left.value, str) and _is_brittle_prose_string(cmp.left.value):
                        _emit(
                            _SLOP_RULE_COUNT_PROSE,
                            "brittle_prose_substring_assert",
                            node,
                            cmp.left.value[:60],
                            "Brittle exact prose substring assertion against documentation file.",
                            "Assert structural headers, CLI flags, JSON keys, or contract regex invariants instead of exact prose.",
                        )

            elif isinstance(node, ast.Call):
                dotted = _dotted_call_name(node.func)
                attr = node.func.attr if isinstance(node.func, ast.Attribute) else (node.func.id if isinstance(node.func, ast.Name) else "")

                if attr == "assertEqual" and len(node.args) >= 2:
                    len_arg = _is_len_call(node.args[0])
                    int_val = _is_positive_int_literal(node.args[1])
                    if len_arg is None or int_val is None:
                        len_arg = _is_len_call(node.args[1])
                        int_val = _is_positive_int_literal(node.args[0])
                    if len_arg is not None and int_val is not None:
                        is_local_lit = isinstance(len_arg, ast.Name) and len_arg.id in local_literals
                        if not is_local_lit and (int_val >= 5 or (int_val >= 2 and _expr_references_inventory(len_arg))):
                            _emit(
                                _SLOP_RULE_COUNT_PROSE,
                                "hardcoded_count_assertion",
                                node,
                                f"len({_safe_unparse(len_arg)}) == {int_val}",
                                f"Hardcoded count assertion len({_safe_unparse(len_arg)}) == {int_val} is brittle.",
                                "Assert >=/<= invariants, membership, or exact behavior on a synthetic fixture.",
                            )
                        if (
                            not is_local_lit
                            and _SLOP_REGISTRY_NAME_RE.search(_safe_unparse(len_arg))
                            and _SLOP_RULE_COUNT_PROSE not in valid_waivers.get(int(getattr(node, "lineno", 1)), set())
                        ):
                            _emit(
                                _SLOP_RULE_CEMENT_TEST,
                                "exact_registry_equality",
                                node,
                                f"len({_safe_unparse(len_arg)}) == {int_val}",
                                f"Exact registry count assertion len({_safe_unparse(len_arg)}) == {int_val} cements registry size.",
                                "Assert >=/<= invariants or membership of required entries instead of exact registry size.",
                            )
                    else:
                        _check_cement_equality(node, node.args[0], node.args[1], local_literals)
                if is_test_fn and attr in ("assertIn", "assertEqual") and len(node.args) >= 2:
                    a0, a1 = node.args[0], node.args[1]
                    if (
                        isinstance(a0, ast.Constant)
                        and isinstance(a0.value, str)
                        and _is_workflow_content_expr(a1, workflow_vars)
                    ) or (
                        attr == "assertEqual"
                        and isinstance(a1, ast.Constant)
                        and isinstance(a1.value, str)
                        and _is_workflow_content_expr(a0, workflow_vars)
                    ):
                        lit_val = a0.value if isinstance(a0, ast.Constant) and isinstance(a0.value, str) else a1.value
                        _emit(
                            _SLOP_RULE_CEMENT_TEST,
                            "workflow_yaml_string_grep",
                            node,
                            str(lit_val)[:60],
                            "Raw string assertion against .github/workflows YAML content is brittle.",
                            "Parse the workflow YAML with yaml.safe_load() and assert structured keys/values instead.",
                        )
                if reads_doc and attr in ("assertIn", "assertEqual") and node.args:
                    if isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str) and _is_brittle_prose_string(node.args[0].value):
                        _emit(
                            _SLOP_RULE_COUNT_PROSE,
                            "brittle_prose_substring_assert",
                            node,
                            node.args[0].value[:60],
                            "Brittle exact prose substring assertion against documentation file.",
                            "Assert structural headers, CLI flags, JSON keys, or contract regex invariants instead of exact prose.",
                        )

                # Rule 2a: private_helper_mock_ceremony
                target_str, is_private = _extract_patch_target(node, dotted)
                if target_str is not None and is_private and not _is_external_io_target(target_str):
                    _emit(
                        _SLOP_RULE_MOCK_BEHAVIOR,
                        "private_helper_mock_ceremony",
                        node,
                        target_str,
                        f"Patching private helper '{target_str}' couples test to internal implementation.",
                        "Test public behavior or inject a real/external boundary fake instead of patching private helpers.",
                    )

                # Track mock metrics for Rule 2b
                if is_test_fn:
                    if (
                        dotted in ("patch", "mock.patch", "patch.object", "mock.patch.object", "monkeypatch.setattr", "MagicMock", "Mock")
                        or dotted.endswith((".patch", ".patch.object", ".MagicMock", ".Mock"))
                    ):
                        if target_str is None or not _is_external_io_target(target_str):
                            mock_patches += 1
                    if isinstance(node.func, ast.Attribute) and node.func.attr in _SLOP_MOCK_ASSERT_ATTRS:
                        mock_asserts += 1
                    elif isinstance(node.func, ast.Attribute) and node.func.attr.startswith("assert"):
                        refs_mock = any(
                            (isinstance(sub, ast.Name) and sub.id in mock_vars)
                            or (isinstance(sub, ast.Attribute) and sub.attr in _SLOP_MOCK_STATE_ATTRS)
                            for sub in ast.walk(node)
                        )
                        if not refs_mock:
                            real_asserts += 1

            if is_test_fn and isinstance(node, ast.Assert):
                refs_mock = any(
                    (isinstance(sub, ast.Name) and sub.id in mock_vars)
                    or (isinstance(sub, ast.Attribute) and sub.attr in _SLOP_MOCK_STATE_ATTRS)
                    for sub in ast.walk(node.test)
                )
                if not refs_mock:
                    real_asserts += 1

        # Rule 2b: mock_only_assertion_ceremony
        if is_test_fn and (
            (mock_asserts >= 1 and real_asserts == 0)
            or (mock_patches >= 3 and mock_asserts >= 2 and mock_asserts > real_asserts)
        ):
            _emit(
                _SLOP_RULE_MOCK_BEHAVIOR,
                "mock_only_assertion_ceremony",
                func_node,
                func_node.name,
                f"Test '{func_node.name}' relies on mock call assertions (mock_patches={mock_patches}, mock_asserts={mock_asserts}, real_asserts={real_asserts}).",
                "Assert observable return values, state changes, or real I/O outputs instead of only mock interactions.",
            )

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _check_function(node)

    # Cement test check 3: wave_snapshot_filename
    fname = Path(path).name
    if _SLOP_WAVE_FILENAME_RE.match(fname):
        raw_findings.append(
            _build_slop_finding(
                rule=_SLOP_RULE_CEMENT_TEST,
                kind="wave_snapshot_filename",
                severity="P1",
                path=path,
                line=1,
                col=0,
                symbol=fname,
                evidence=fname,
                message=f"Test filename '{fname}' embeds a wave snapshot prefix instead of a durable domain name.",
                remediation="Rename the test file after the module or behavioral contract it verifies.",
            )
        )

    all_findings = invalid_waiver_findings + raw_findings
    all_findings.sort(key=lambda item: (item["line"], item["col"], item["rule"], item["kind"], item["symbol"]))
    return all_findings


def _parse_unified_diff_lines(diff_text: str) -> dict[str, set[int]]:
    added_lines: dict[str, set[int]] = {}
    current_path: str | None = None
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            current_path = line[6:].strip()
            added_lines.setdefault(current_path, set())
        elif line.startswith("@@ ") and current_path is not None:
            match = _SLOP_HUNK_RE.match(line)
            if not match:
                continue
            start = int(match.group(1))
            count = int(match.group(2)) if match.group(2) is not None else 1
            if count > 0:
                added_lines[current_path].update(range(start, start + count))
    return added_lines


def _load_slop_baseline(baseline_path: Path) -> set[str]:
    data = json.loads(baseline_path.read_text(encoding="utf-8"))
    if isinstance(data, list) and all(isinstance(item, str) for item in data):
        return set(data)
    if isinstance(data, dict):
        fps = data.get("fingerprints")
        if isinstance(fps, list) and all(isinstance(item, str) for item in fps):
            return set(fps)
    raise ValueError("Baseline JSON must be a list of fingerprint strings or {'fingerprints': [...]}.")


def _slop_summary(findings: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    by_severity: dict[str, int] = {"P0": 0, "P1": 0, "P2": 0}
    by_rule: dict[str, int] = {}
    by_kind: dict[str, int] = {}
    for item in findings:
        sev = str(item.get("severity", "P1"))
        by_severity[sev] = by_severity.get(sev, 0) + 1
        rule = str(item.get("rule", ""))
        by_rule[rule] = by_rule.get(rule, 0) + 1
        kind = str(item.get("kind", ""))
        by_kind[kind] = by_kind.get(kind, 0) + 1
    return {
        "total_findings": len(findings),
        "by_severity": by_severity,
        "by_rule": by_rule,
        "by_kind": by_kind,
    }


def scan_tdd_slop_guard(
    repo_root: Path | str,
    *,
    target_paths: Sequence[Path | str] | None = None,
    diff_base: str | None = None,
    baseline_path: Path | str | None = None,
    strict: bool = True,
) -> dict[str, Any]:
    """Run the fail-closed AST ``TDD_SLOP_GUARD`` scanner over test files."""
    root = Path(repo_root).resolve()
    baseline_str = str(baseline_path) if baseline_path is not None else None

    def _error_result(message: str) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "detector": DETECTOR_TDD_SLOP_GUARD,
            "repo_root": str(root),
            "passed": False,
            "strict": strict,
            "diff_base": diff_base,
            "baseline_path": baseline_str,
            "scanned_files": 0,
            "findings": [],
            "parse_errors": [],
            "exit_code": 2,
            "error": message,
            "summary": _slop_summary([]),
        }

    suppressed_fps: set[str] = set()
    if baseline_path is not None:
        bp = Path(baseline_path)
        if not bp.is_absolute():
            bp = root / bp
        try:
            suppressed_fps = _load_slop_baseline(bp)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            return _error_result(f"Failed to load baseline '{baseline_path}': {exc}")

    diff_lines_by_path: dict[str, set[int]] | None = None
    if diff_base is not None:
        diff_scope = [str(p) for p in target_paths] if target_paths else ["tests/"]
        cmd = ["git", "diff", "-U0", f"{diff_base}...HEAD", "--", *diff_scope]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(root),
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            return _error_result(f"Failed to run git diff for diff_base '{diff_base}': {exc}")
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "git diff failed").strip()
            return _error_result(f"Unable to resolve diff_base '{diff_base}': {err}")
        diff_lines_by_path = _parse_unified_diff_lines(proc.stdout)

    if diff_lines_by_path is not None:
        files = [
            root / rel
            for rel in sorted(diff_lines_by_path)
            if rel.endswith(".py") and (root / rel).is_file()
        ]
    else:
        effective_targets: Sequence[Path | str] = target_paths if target_paths is not None else [root / "tests"]
        files = _collect_python_target_files(root, effective_targets)

    findings: list[dict[str, Any]] = []
    parse_errors: list[dict[str, Any]] = []

    for file_path in files:
        rel = _display_path(file_path, root)
        text = _read_text_safe(file_path)
        if text is None:
            continue
        try:
            file_findings = extract_tdd_slop_guard_evidence(text, path=rel)
        except (SyntaxError, ValueError) as exc:
            parse_errors.append({"path": rel, "error": str(exc)})
            continue
        if diff_lines_by_path is not None:
            allowed_lines = diff_lines_by_path.get(rel, set())
            file_findings = [f for f in file_findings if f["line"] in allowed_lines]
        if suppressed_fps:
            file_findings = [f for f in file_findings if f["fingerprint"] not in suppressed_fps]
        findings.extend(file_findings)

    has_blocking = bool(findings) or (strict and bool(parse_errors))
    passed = not has_blocking
    exit_code = 0 if passed else 1

    return {
        "schema_version": SCHEMA_VERSION,
        "detector": DETECTOR_TDD_SLOP_GUARD,
        "repo_root": str(root),
        "passed": passed,
        "strict": strict,
        "diff_base": diff_base,
        "baseline_path": baseline_str,
        "scanned_files": len(files),
        "findings": findings,
        "parse_errors": parse_errors,
        "exit_code": exit_code,
        "summary": _slop_summary(findings),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -B -m fractalpus.anti_sandbag_auditor",
        description="Audit PCP contracts, concurrency caps, and learned-helplessness deferrals.",
    )
    parser.add_argument("--repo", default=".", help="Repository root path (default: .).")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    parser.add_argument("--strict", action="store_true", help="Fail on any finding including P2.")
    parser.add_argument("--pcp-only", action="store_true", help="Audit PCP contracts only.")
    parser.add_argument(
        "--scan-python",
        action="store_true",
        default=True,
        dest="scan_python",
        help="Include AST hard-cap slop findings from Python source files as blocking findings (default: enabled).",
    )
    parser.add_argument(
        "--no-scan-python",
        action="store_false",
        dest="scan_python",
        help="Skip AST hard-cap and TDD theater scans on Python source files (recorded in skipped_checks).",
    )
    parser.add_argument(
        "--tdd-slop-guard",
        action="store_true",
        help="Run the fail-closed AST TDD_SLOP_GUARD scanner on test files.",
    )
    parser.add_argument(
        "--cellular-taste",
        action="store_true",
        help="Run the advisory Amdahl / Cellular-Taste PR Physics Check vs --diff-base.",
    )
    parser.add_argument(
        "--diff-base",
        default=None,
        metavar="REF",
        help="For --tdd-slop-guard or --cellular-taste, compare added/modified lines vs git REF...HEAD.",
    )
    parser.add_argument(
        "--baseline",
        default=None,
        metavar="PATH",
        help="For --tdd-slop-guard, JSON file of suppressed fingerprints.",
    )
    parser.add_argument(
        "--target",
        nargs="+",
        dest="targets",
        default=None,
        metavar="PATH",
        help="Optional explicit file or directory path(s) to scan.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.tdd_slop_guard:
        result = scan_tdd_slop_guard(
            args.repo,
            target_paths=args.targets,
            diff_base=args.diff_base,
            baseline_path=args.baseline,
            strict=True if args.strict else True,
        )
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            status = "PASS" if result["passed"] else "FAIL"
            summary = result["summary"]
            print(
                f"[tdd_slop_guard] {status} | scanned={result['scanned_files']} "
                f"| findings={summary['total_findings']} | parse_errors={len(result['parse_errors'])}"
            )
            if result.get("error"):
                print(f"  ERROR: {result['error']}")
            for item in result["findings"]:
                print(
                    f"  [{item['severity']}] {item['rule']}:{item['kind']} "
                    f"{item['path']}:{item['line']} [{item['fingerprint']}] -> {item['evidence']!r}"
                )
        return int(result["exit_code"])
    if args.cellular_taste or args.diff_base is not None:
        result = audit_cellular_taste_diff(
            args.repo,
            diff_base=args.diff_base or "origin/main",
            target_paths=args.targets,
            strict=args.strict,
        )
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            status = "PASS" if result["passed"] else "ERROR"
            summary = result["summary"]
            print(
                f"[cellular_taste] {status} | diff_base={result['diff_base']} "
                f"| findings={summary['total_findings']}"
            )
            if result.get("error"):
                print(f"  ERROR: {result['error']}")
            for item in result["findings"]:
                print(
                    f"  [{item['severity']}] {item['detector']} "
                    f"{item['path']}:{item['line']} -> {item['evidence']}"
                )
        return int(result["exit_code"])
    result = audit_repo(
        args.repo,
        pcp_only=args.pcp_only,
        target_paths=args.targets,
        strict=args.strict,
        scan_python=args.scan_python,
        diff_base=None,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        status = "PASS" if result["passed"] else "FAIL"
        summary = result["summary"]
        print(
            f"[anti_sandbag_auditor] {status} | findings={summary['total_findings']} "
            f"| P0={summary['by_severity'].get('P0', 0)} "
            f"P1={summary['by_severity'].get('P1', 0)} "
            f"P2={summary['by_severity'].get('P2', 0)} "
            f"| topology_unlimited={result['topology_unlimited']}"
        )
        pcp = result.get("pcp_contracts")
        if pcp:
            print(
                f"  PCP contracts: {'PASS' if pcp['passed'] else 'FAIL'} "
                f"(checked={len(pcp['checked_files'])}, "
                f"missing_files={len(pcp['missing_files'])}, "
                f"missing_invariants={len(pcp['missing_invariants'])})"
            )
            for mf in pcp["missing_files"]:
                print(f"    MISSING FILE: {mf}")
            for inv in pcp["missing_invariants"]:
                print(f"    MISSING INVARIANT: {inv['file']} :: {inv['invariant']}")
        ct = result.get("cellular_taste")
        if ct:
            if not ct.get("checked"):
                print(f"  Cellular taste: SKIPPED ({ct.get('skipped_reason', 'not checked')})")
            else:
                ct_total = ct.get("summary", {}).get("total_findings", 0)
                print(f"  Cellular taste: ADVISORY ({ct_total} findings)")
        for item in result["findings"]:
            print(
                f"  [{item['severity']}] {item['detector']} "
                f"{item['path']}:{item['line']} -> {item['evidence']!r}"
            )
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
