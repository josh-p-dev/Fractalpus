"""Autonomic Programs-vs-Intelligence Philosophy & Contradiction Auditor (#3692).

Discovers violations of Fractalpus's core philosophy:
  "Programs should establish what is true, what is possible, what is permitted,
   what resources are available, and what actually happened. Intelligence should
   determine what those facts mean, which strategy to pursue, and how ambitious
   that strategy should be. Experience should continuously improve those judgments."

Three violation classes:
  1. ``HEURISTIC_ORG_DECIDER``: Deterministic code using hardcoded numeric cutoffs
     (e.g. ``len(files) > N``, ``sniper_max_<unit>``, ``diff_lines > N``,
     ``max_workers``) to decide org behavior, topology routing, planning depth,
     or strategy instead of System-1/System-2 + Experience.
  2. ``CONSTITUTION_CONTRADICTION``: Self-contradictory directives across
     ``rules/AGENTS.md``, ``AGENTS.md``, ``skills/*/SKILL.md``, ``pcp/*.md``,
     and ``.ops/MISSION.json`` (e.g. "Zero invented caps" coexisting with
     "Mandate 4-tier hierarchy for > 20 files").
  3. ``DISCOVERY_SPACE_AMPUTATOR``: Hard gates blocking a safe, disjoint strategy
     before bandits/BAI/Experience can attempt it and observe its real outcome
     (explicitly separating legitimate hard safety/privacy/disjoint-lock walls
     from strategy-amputating caps).

Pipeline:
  - System-0 factual extraction (Python AST + constitution/rule clause extraction).
  - Optional System-1 (``jev-1.16.0`` ``noul``/``choice`` calibrated gate).
  - Optional System-2 (OpenRouter ``deepseek/deepseek-v4.1-flash-1214:floor`` via
    ``OpenRouterClient`` with ``sort="price"`` and disk cache).
  - Honest receipts: ``engine`` is ``deterministic_structural_probe`` whenever
    offline or when live S1/S2 clients are not invoked.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from typing import Any

SCHEMA_VERSION = "PhilosophyAuditReportV1"
OPENROUTER_FLOOR_MODEL = "deepseek/deepseek-v4.1-flash-1214:floor"

VIOLATION_KINDS: tuple[str, ...] = (
    "HEURISTIC_ORG_DECIDER",
    "CONSTITUTION_CONTRADICTION",
    "DISCOVERY_SPACE_AMPUTATOR",
)

SEVERITIES: tuple[str, ...] = ("critical", "high", "medium", "low")

_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".worktrees",
        "worktrees",
        "__pycache__",
        "node_modules",
        ".venv",
        "venv",
        "captures",
        "dist",
        "build",
    }
)

# Legitimate hard safety / privacy / disjoint-lock rails MUST NEVER be flagged.
_SAFETY_RAIL_TOKENS: frozenset[str] = frozenset(
    {
        "secret",
        "secrets",
        "credential",
        "credentials",
        "api_key",
        "apikey",
        "password",
        "private_key",
        "token",
        "force_push",
        "force-push",
        "no-verify",
        "no_verify",
        "disjoint",
        "file_lock",
        "file-lock",
        "overlapping_writer",
        "forbidden_path",
        "max_staged_blob",
        "blob_mb",
        "privacy",
        "pii",
        "captcha",
        "payment",
        "mfa",
        "sandbox",
        "airgap",
        "redact",
        "security",
        "auth",
    }
)

# Identifiers in Python AST that signal org/topology/strategy numeric cutoffs.
_SNIPER_CAP_IDENT_RE = re.compile(r"\bsniper_(?:max|limit|cap)_\w+\b", re.I)
_ORG_METRIC_IDENTIFIERS: frozenset[str] = frozenset(
    {
        "max_workers",
        "max_tabs",
        "max_parallel",
        "max_parallel_l1",
        "max_parallel_l2",
        "max_parallel_l3",
        "max_subagents",
        "diff_lines",
        "changed_files",
        "file_count",
        "num_files",
        "files_count",
        "hard_cap",
        "tier_cutoff",
        "topology_threshold",
        "planning_depth",
        "sniper_limit",
    }
)

_ORG_CONTEXT_TOKENS: frozenset[str] = frozenset(
    {
        "sniper",
        "topology",
        "hierarchy",
        "tier",
        "l0",
        "l1",
        "l2",
        "l3",
        "swarm",
        "worker",
        "workers",
        "subagent",
        "subagents",
        "strategy",
        "plan",
        "planning",
        "escalate",
        "route",
        "routing",
        "dispatch",
        "lane",
        "wave",
        "fanout",
        "parallel",
        "concurrency",
    }
)

_LEN_TARGET_NAMES: frozenset[str] = frozenset(
    {
        "files",
        "changed_files",
        "modified_files",
        "touched_files",
        "paths",
        "targets",
        "workers",
        "subagents",
        "lanes",
        "tasks",
        "diff_lines",
        "lines",
    }
)

_AMPUTATOR_EXC_TOKENS: tuple[str, ...] = (
    "limit",
    "cap",
    "exceeded",
    "sniper",
    "topology",
    "quota",
    "max",
    "threshold",
    "blocked",
    "forbidden",
    "disallowed",
)

# Constitution clause patterns for anti-cap / intelligence principles vs numeric org mandates.
_PRINCIPLE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bzero\s+invented\s+caps\b", re.I),
    re.compile(r"\bintelligence\s+(?:owns|should\s+determine)\s+(?:meaning|what\s+those\s+facts\s+mean|strategy)\b", re.I),
    re.compile(r"\bunlimited\b.*\b(?:parallelism|disjoint|default)\b", re.I),
    re.compile(r"\bno\s+arbitrary\s+(?:slot\s+)?caps\b", re.I),
    re.compile(r"\bban\s+`?hard_cap", re.I),
    re.compile(r"\bexperience\s+should\s+continuously\s+improve\b", re.I),
)

_MANDATE_CAP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:mandate|require|enforce|force|must\s+use|block\s+sniper)\b[^.\n]{0,80}\b(?:4-tier|four-tier|hierarchy|l0\s*->\s*l1|full\s+org)\b[^.\n]{0,60}\b(?:>|>=|exceeding|over|more\s+than)\s*\d+\s*(?:files|lines|workers|tasks)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:>|>=|exceeding|over|more\s+than)\s*\d+\s*(?:files|lines)\b[^.\n]{0,80}\b(?:mandate|require|must\s+use|strict\s+4-tier|4-tier\s+hierarchy)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:hard\s+cap|maximum|max\s+limit|never\s+exceed)\s+(?:of\s+)?\d+\s*(?:workers|tabs|subagents|lanes|files)\b",
        re.I,
    ),
    re.compile(
        r"\bsniper_(?:max|limit|cap)_\w+\b[^.\n]{0,60}\b(?:mandate|block|reject|forbid|must\s+not|cannot)\b",
        re.I,
    ),
)


@dataclass(frozen=True)
class PhilosophyViolationV1:
    """Structured finding emitted by the Programs-vs-Intelligence auditor."""

    kind: str
    severity: str
    path: str
    line: int
    contradicting_clause: str
    explanation: str
    suggested_root_collapse: str
    engine: str
    confidence: float = 0.85

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "severity": self.severity,
            "path": self.path,
            "line": int(self.line),
            "contradicting_clause": self.contradicting_clause,
            "explanation": self.explanation,
            "suggested_root_collapse": self.suggested_root_collapse,
            "engine": self.engine,
            "confidence": round(float(self.confidence), 4),
        }


@dataclass(frozen=True)
class PhilosophyAuditReportV1:
    """Versioned report from the autonomic Programs-vs-Intelligence auditor."""

    schema_version: str
    generated_at: str
    repo_root: str
    engine: str
    files_scanned: int
    violations: tuple[PhilosophyViolationV1, ...]
    counts_by_kind: dict[str, int]
    receipts: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "generated_at": self.generated_at,
            "repo_root": self.repo_root,
            "engine": self.engine,
            "files_scanned": self.files_scanned,
            "violations": [v.to_dict() for v in self.violations],
            "counts_by_kind": dict(self.counts_by_kind),
            "receipts": dict(self.receipts),
        }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_safety_rail_text(text: str) -> bool:
    lowered = text.lower()
    tokens = set(re.findall(r"[a-z0-9_-]+", lowered))
    if tokens & _SAFETY_RAIL_TOKENS:
        return True
    if any(
        phrase in lowered
        for phrase in (
            "no secret",
            "zero secret",
            "no force-push",
            "no force push",
            "disjoint file",
            "file lock",
            "one writer per file",
            "forbidden_path_patterns",
            "max_staged_blob_mb",
        )
    ):
        return True
    return False


def _rel_posix(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _extract_numeric_constant(node: ast.AST) -> int | float | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        inner = _extract_numeric_constant(node.operand)
        return -inner if inner is not None else None
    return None


def _expr_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            names.add(child.id.lower())
        elif isinstance(child, ast.Attribute):
            names.add(child.attr.lower())
    return names


def _is_len_of_org_target(node: ast.AST) -> str | None:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "len" and node.args:
        arg_names = _expr_names(node.args[0])
        matched = arg_names & _LEN_TARGET_NAMES
        if matched:
            return f"len({sorted(matched)[0]})"
    return None


def _is_set_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Set):
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"set", "frozenset"}:
        return True
    return False


def _is_bounds_check(comp: ast.Compare) -> bool:
    """Return True for chained range/bounds checks like ``1 <= line_no <= len(lines)``."""
    if len(comp.ops) < 2:
        return False
    all_lt = all(isinstance(op, (ast.Lt, ast.LtE)) for op in comp.ops)
    all_gt = all(isinstance(op, (ast.Gt, ast.GtE)) for op in comp.ops)
    return all_lt or all_gt


def _compare_uses_org_cutoff(comp: ast.Compare) -> tuple[bool, str]:
    """Return (is_org_cutoff, description) when an AST Compare checks a numeric org/strategy cutoff."""
    if not comp.ops or not comp.comparators:
        return False, ""
    if not any(isinstance(op, (ast.Gt, ast.GtE, ast.Lt, ast.LtE)) for op in comp.ops):
        return False, ""

    # Exclude chained bounds checks (e.g. ``1 <= line_no <= len(lines)``).
    if _is_bounds_check(comp):
        return False, ""

    # Exclude lower-bound sanity guards against MIN_* constants (e.g. ``int(max_tabs) < MIN_SWARM_TABS``).
    if len(comp.ops) == 1 and len(comp.comparators) == 1:
        op = comp.ops[0]
        left_names = _expr_names(comp.left)
        right_names = _expr_names(comp.comparators[0])
        if isinstance(op, (ast.Lt, ast.LtE)) and any(n.startswith("min_") for n in right_names):
            return False, ""
        if isinstance(op, (ast.Gt, ast.GtE)) and any(n.startswith("min_") for n in left_names):
            return False, ""

    all_nodes = [comp.left, *comp.comparators]

    # Exclude set subset/superset comparisons (e.g. ``set(a) <= set(b)``).
    if any(_is_set_expr(n) for n in all_nodes):
        return False, ""

    numeric_vals = [
        val for n in all_nodes if (val := _extract_numeric_constant(n)) is not None
    ]
    # Exclude non-positive/empty sanity guards (<= 0, < 1, == 0) and trivial
    # single-vs-multi cardinality checks (<= 1, > 1). Require N >= 2 when
    # comparing against a numeric literal.
    if numeric_vals and not any(v >= 2 for v in numeric_vals):
        return False, ""

    has_numeric = bool(numeric_vals)
    all_names: set[str] = set()
    len_desc: str | None = None
    for n in all_nodes:
        all_names |= _expr_names(n)
        if len_desc is None:
            len_desc = _is_len_of_org_target(n)

    # Exempt legitimate safety/privacy/disjoint-lock checks.
    if all_names & _SAFETY_RAIL_TOKENS:
        return False, ""

    matched_metric = all_names & _ORG_METRIC_IDENTIFIERS
    if matched_metric:
        return True, sorted(matched_metric)[0]
    matched_sniper_cap = sorted(n for n in all_names if _SNIPER_CAP_IDENT_RE.fullmatch(n))
    if matched_sniper_cap:
        return True, matched_sniper_cap[0]
    if has_numeric and len_desc is not None:
        return True, len_desc
    return False, ""


def _body_amputates_strategy(body: Sequence[ast.stmt], source_lines: Sequence[str]) -> tuple[bool, str]:
    """Check if an If-body raises a cap/limit error or hard-blocks execution."""
    for stmt in body:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Raise) and node.exc is not None:
                exc_text = ast.unparse(node.exc) if hasattr(ast, "unparse") else ""
                if _is_safety_rail_text(exc_text):
                    return False, ""
                lowered = exc_text.lower()
                if any(tok in lowered for tok in _AMPUTATOR_EXC_TOKENS) or isinstance(
                    node.exc, (ast.Call, ast.Name)
                ):
                    return True, f"raises {exc_text[:80]}"
            if isinstance(node, ast.Return) and node.value is not None:
                ret_text = ast.unparse(node.value) if hasattr(ast, "unparse") else ""
                if _is_safety_rail_text(ret_text):
                    return False, ""
                lowered = ret_text.lower()
                if any(tok in lowered for tok in ("blocked", "reject", "forbid", "deny", "false")):
                    return True, f"hard-blocks via return {ret_text[:80]}"
    # Check if body comments/text explicitly mention safety rails.
    if body:
        start = max(0, getattr(body[0], "lineno", 1) - 1)
        end = min(len(source_lines), getattr(body[-1], "end_lineno", start + 1))
        snippet = " ".join(source_lines[start:end])
        if _is_safety_rail_text(snippet):
            return False, ""
    return False, ""


def _extract_python_candidates(path: Path, repo_root: Path) -> list[dict[str, Any]]:
    """System-0 Python AST extractor for HEURISTIC_ORG_DECIDER and DISCOVERY_SPACE_AMPUTATOR."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return []
    try:
        tree = ast.parse(text, filename=str(path))
    except SyntaxError:
        return []

    rel = _rel_posix(path, repo_root)
    lines = text.splitlines()
    candidates: list[dict[str, Any]] = []
    seen_lines: set[int] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.If):
            lineno = getattr(node, "lineno", 1)
            if lineno in seen_lines:
                continue
            comparisons = [n for n in ast.walk(node.test) if isinstance(n, ast.Compare)]
            for comp in comparisons:
                is_cutoff, metric_desc = _compare_uses_org_cutoff(comp)
                if not is_cutoff:
                    continue
                snippet = lines[lineno - 1].strip() if 0 <= lineno - 1 < len(lines) else ""
                if _is_safety_rail_text(snippet):
                    continue

                amputates, amp_reason = _body_amputates_strategy(node.body, lines)
                body_names = set()
                for stmt in node.body:
                    body_names |= _expr_names(stmt)
                if body_names & _SAFETY_RAIL_TOKENS:
                    continue

                # Check if the surrounding function or branch actually relates to org/strategy decisions
                # OR explicitly amputates via raise/block.
                if amputates:
                    seen_lines.add(lineno)
                    candidates.append(
                        {
                            "kind": "DISCOVERY_SPACE_AMPUTATOR",
                            "severity": "high",
                            "path": rel,
                            "line": lineno,
                            "contradicting_clause": f"{snippet} ({amp_reason})",
                            "explanation": (
                                f"Hard numeric gate on `{metric_desc}` ({amp_reason}) amputates a potentially "
                                "safe, disjoint strategy before System-1/System-2 + Experience can attempt it "
                                "and observe real outcomes."
                            ),
                            "suggested_root_collapse": (
                                "Replace the hard numeric gate with factual telemetry passed to System-1/System-2 "
                                "routing + bandit/Experience feedback, preserving only hard safety/disjoint-lock walls."
                            ),
                        }
                    )
                    break

                if (
                    (body_names & _ORG_CONTEXT_TOKENS)
                    or (metric_desc in _ORG_METRIC_IDENTIFIERS)
                    or _SNIPER_CAP_IDENT_RE.fullmatch(metric_desc)
                ):
                    seen_lines.add(lineno)
                    candidates.append(
                        {
                            "kind": "HEURISTIC_ORG_DECIDER",
                            "severity": "medium",
                            "path": rel,
                            "line": lineno,
                            "contradicting_clause": snippet,
                            "explanation": (
                                f"Deterministic numeric threshold on `{metric_desc}` decides org topology, "
                                "planning depth, or strategy instead of delegating meaning to Intelligence + Experience."
                            ),
                            "suggested_root_collapse": (
                                "Emit factual scope/resource signals from code and let System-1/System-2 + "
                                "Experience choose topology and strategy dynamically."
                            ),
                        }
                    )
                    break

    return candidates


def _iter_constitution_files(repo_root: Path) -> list[Path]:
    files: list[Path] = []
    for rel in ("rules/AGENTS.md", "AGENTS.md", ".ops/MISSION.json"):
        p = repo_root / rel
        if p.is_file():
            files.append(p)
    for folder, pattern in (("skills", "**/SKILL.md"), ("pcp", "*.md")):
        base = repo_root / folder
        if base.is_dir():
            files.extend(sorted(p for p in base.glob(pattern) if p.is_file()))
    # Deduplicate preserving order.
    seen: set[Path] = set()
    unique: list[Path] = []
    for f in files:
        rf = f.resolve()
        if rf not in seen:
            seen.add(rf)
            unique.append(f)
    return unique


def _extract_constitution_clauses(repo_root: Path) -> tuple[list[dict[str, Any]], int]:
    """System-0 extractor for CONSTITUTION_CONTRADICTION across rules/skills/pcp/MISSION."""
    files = _iter_constitution_files(repo_root)
    principles: list[tuple[str, int, str]] = []
    mandate_caps: list[tuple[str, int, str]] = []

    for fpath in files:
        rel = _rel_posix(fpath, repo_root)
        try:
            raw = fpath.read_text(encoding="utf-8-sig")
        except OSError:
            continue
        for idx, line in enumerate(raw.splitlines(), start=1):
            cleaned = line.strip()
            if not cleaned or len(cleaned) < 12:
                continue
            if _is_safety_rail_text(cleaned):
                continue
            if any(pat.search(cleaned) for pat in _PRINCIPLE_PATTERNS):
                principles.append((rel, idx, cleaned))
            if any(pat.search(cleaned) for pat in _MANDATE_CAP_PATTERNS):
                mandate_caps.append((rel, idx, cleaned))

    candidates: list[dict[str, Any]] = []
    if not principles or not mandate_caps:
        return candidates, len(files)

    primary_principle = principles[0]
    for cap_path, cap_line, cap_text in mandate_caps:
        # Prefer a principle from the same file if one exists.
        matching_principle = next(
            (p for p in principles if p[0] == cap_path),
            primary_principle,
        )
        p_path, p_line, p_text = matching_principle
        candidates.append(
            {
                "kind": "CONSTITUTION_CONTRADICTION",
                "severity": "high",
                "path": cap_path,
                "line": cap_line,
                "contradicting_clause": f"{p_path}:{p_line}: {p_text[:160]}",
                "explanation": (
                    f"Directive `{cap_text[:140]}` imposes a hardcoded numeric org/topology cap that "
                    f"directly contradicts `{p_path}:{p_line}` (`{p_text[:120]}`)."
                ),
                "suggested_root_collapse": (
                    "Remove the hardcoded numeric org mandate and replace it with factual risk/coupling "
                    "signals evaluated by System-1/System-2 + Experience."
                ),
            }
        )

    return candidates, len(files)


def _has_jev_key() -> bool:
    try:
        from fractalpus import jev_adapter as _ja

        if callable(getattr(_ja, "is_configured", None)) and _ja.is_configured():
            return True
    except Exception:
        pass
    return bool(
        os.environ.get("JEV_API_KEY", "").strip()
        or os.environ.get("TYPESAFE_API_KEY", "").strip()
        or os.environ.get("SYSTEMONE_API_KEY", "").strip()
        or os.environ.get("FRACTALPUS_JEV_API_KEY", "").strip()
    )


def _has_openrouter_key() -> bool:
    try:
        from fractalpus.intel.openrouter_client import resolve_openrouter_key

        if resolve_openrouter_key() is not None:
            return True
    except Exception:
        pass
    return bool(os.environ.get("OPENROUTER_API_KEY", "").strip())


def _default_s1_jev_client(candidate: Mapping[str, Any]) -> Mapping[str, Any]:
    """Live hosted ``jev-1.16.0`` S1 gate via ``fractalpus.jev_adapter.ask_pack``."""
    from fractalpus import jev_adapter as _ja

    model_slug = (
        os.environ.get("FRACTALPUS_PHILOSOPHY_JEV_MODEL", "").strip()
        or getattr(_ja, "DEFAULT_MODEL", "jev-1.16.0")
    )
    questions = [
        {
            "id": "is_philosophy_violation",
            "type": "noul",
            "instructions": (
                "Is this candidate a genuine Programs-vs-Intelligence philosophy violation "
                "(hardcoded numeric org decider, constitution contradiction, or discovery-space "
                "amputator) rather than a legitimate hard safety/privacy/disjoint-lock wall?"
            ),
        },
        {
            "id": "kind",
            "type": "choice",
            "instructions": "Classify the candidate strictly into one of the four options.",
            "criteria": {
                "HEURISTIC_ORG_DECIDER": "Deterministic numeric cutoff deciding org topology, planning depth, or strategy.",
                "CONSTITUTION_CONTRADICTION": "Directive contradicting Fractalpus's anti-cap / Programs-vs-Intelligence constitution.",
                "DISCOVERY_SPACE_AMPUTATOR": "Hard gate blocking a safe, disjoint strategy before Intelligence + Experience can test it.",
                "LEGITIMATE_SAFETY_RAIL": "Legitimate hard safety, privacy, secret, or disjoint file-lock rail.",
            },
        },
    ]
    decision = _ja.ask_pack(
        dict(candidate),
        questions,
        model=model_slug,
        caller_scope="fractalpus.auditor_cells.philosophy_violation_auditor",
        emit_receipt=True,
    )
    if getattr(decision, "status", None) != "ok":
        detail = getattr(decision, "fallback_reason", None) or getattr(decision, "error_code", None)
        suffix = f":{detail}" if detail else ""
        raise RuntimeError(f"jev_s1_unavailable:{getattr(decision, 'status', 'unknown')}{suffix}")
    answers = getattr(decision, "answer", None)
    if not isinstance(answers, Mapping):
        raise RuntimeError("jev_s1_unstructured_answer")
    raw_flag = answers.get("is_philosophy_violation")
    if isinstance(raw_flag, bool):
        is_violation = raw_flag
    else:
        is_violation = str(raw_flag or "").strip().lower() in {"yes", "true", "1"}
    kind = str(answers.get("kind") or candidate.get("kind") or "").strip()
    return {
        "is_violation": is_violation and kind != "LEGITIMATE_SAFETY_RAIL",
        "kind": kind if kind in VIOLATION_KINDS else str(candidate.get("kind") or "HEURISTIC_ORG_DECIDER"),
        "confidence": float(getattr(decision, "confidence", 0.85) or 0.85),
        "model": getattr(decision, "answered_model", model_slug) or model_slug,
    }


def _default_s2_openrouter_client(candidate: Mapping[str, Any]) -> Mapping[str, Any]:
    """Live OpenRouter ``deepseek/deepseek-v4.1-flash-1214:floor`` S2 judge via ``OpenRouterClient``."""
    from fractalpus.intel.openrouter_client import OpenRouterClient

    client = OpenRouterClient(
        default_model=OPENROUTER_FLOOR_MODEL,
        cache_enabled=True,
        auto_provider_routing=True,
        fail_open=False,
        agent_id="philosophy_violation_auditor",
    )
    if not client.has_api_key():
        raise RuntimeError("openrouter_api_key_missing")

    system_prompt = (
        "You are Fractalpus's Programs-vs-Intelligence Philosophy Auditor. "
        "Confirm whether the candidate is a real philosophy violation (HEURISTIC_ORG_DECIDER, "
        "CONSTITUTION_CONTRADICTION, or DISCOVERY_SPACE_AMPUTATOR) and NOT a legitimate hard "
        "safety/privacy/disjoint-lock wall. Respond with strict JSON keys: "
        "is_violation (bool), kind (string), severity (critical|high|medium|low), "
        "explanation (string), suggested_root_collapse (string), confidence (0..1)."
    )
    resp = client.ask_json(
        json.dumps(dict(candidate), ensure_ascii=False),
        system=system_prompt,
        model=OPENROUTER_FLOOR_MODEL,
    )
    if not getattr(resp, "ok", False):
        raise RuntimeError(f"openrouter_s2_failed:{getattr(resp, 'error', 'unknown')}")
    parsed = getattr(resp, "parsed_json", None)
    if not isinstance(parsed, Mapping):
        raise RuntimeError("openrouter_s2_invalid_response")
    return {
        "is_violation": bool(parsed.get("is_violation", True)),
        "kind": str(parsed.get("kind") or candidate.get("kind") or "HEURISTIC_ORG_DECIDER"),
        "severity": str(parsed.get("severity") or candidate.get("severity") or "medium"),
        "explanation": str(parsed.get("explanation") or candidate.get("explanation") or ""),
        "suggested_root_collapse": str(
            parsed.get("suggested_root_collapse") or candidate.get("suggested_root_collapse") or ""
        ),
        "confidence": float(parsed.get("confidence", 0.85) or 0.85),
        "model": getattr(resp, "model", OPENROUTER_FLOOR_MODEL) or OPENROUTER_FLOOR_MODEL,
    }


def _iter_python_files(repo_root: Path, scan_paths: Sequence[str] | None = None) -> list[Path]:
    py_files: list[Path] = []
    if scan_paths:
        roots = [repo_root / p for p in scan_paths]
    else:
        roots = [repo_root / "fractalpus", repo_root / "scripts"]
        if not any(r.exists() for r in roots):
            roots = [repo_root]

    for target in roots:
        if target.is_file() and target.suffix == ".py":
            py_files.append(target)
        elif target.is_dir():
            for dirpath, dirnames, filenames in os.walk(target, topdown=True):
                dirnames[:] = [d for d in sorted(dirnames) if d not in _SKIP_DIRS]
                for fname in sorted(filenames):
                    if not fname.endswith(".py"):
                        continue
                    p = Path(dirpath) / fname
                    if "tests" in p.relative_to(repo_root).parts and not scan_paths:
                        continue
                    py_files.append(p)
    return py_files


def audit_philosophy_diff(
    diff_text: str,
    *,
    mode: str = "offline",
    s1_client: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    s2_client: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
) -> list[PhilosophyViolationV1]:
    """Lightweight diff-level probe used by ``anti_fossilization_jev``."""
    added_lines: list[tuple[str, int, str]] = []
    current_file = "<diff>"
    current_line = 0
    for raw in diff_text.splitlines():
        if raw.startswith("+++ b/"):
            current_file = raw[6:].strip()
        elif raw.startswith("@@"):
            m = re.search(r"\+(\d+)", raw)
            if m:
                current_line = int(m.group(1)) - 1
        elif raw.startswith("+") and not raw.startswith("+++"):
            current_line += 1
            added_lines.append((current_file, current_line, raw[1:]))

    violations: list[PhilosophyViolationV1] = []
    for fpath, lineno, line_text in added_lines:
        stripped = line_text.strip()
        if not stripped or _is_safety_rail_text(stripped):
            continue
        if fpath.endswith(".py"):
            if re.search(
                r"\bif\b[^:\n]*(?:len\(\s*(?:files|changed_files|workers|tasks)\s*\)|sniper_(?:max|limit|cap)_\w+|diff_lines|max_workers)\s*(?:>|>=|<|<=)\s*(?:[2-9]|\d{2,})\b",
                stripped,
            ):
                violations.append(
                    PhilosophyViolationV1(
                        kind="HEURISTIC_ORG_DECIDER",
                        severity="medium",
                        path=fpath,
                        line=lineno,
                        contradicting_clause=stripped,
                        explanation="Diff introduces a deterministic numeric org/strategy cutoff.",
                        suggested_root_collapse=(
                            "Emit factual signals and let System-1/System-2 + Experience decide."
                        ),
                        engine="deterministic_structural_probe",
                    )
                )
        elif fpath.endswith(".md") or fpath.endswith(".json"):
            if any(pat.search(stripped) for pat in _MANDATE_CAP_PATTERNS):
                violations.append(
                    PhilosophyViolationV1(
                        kind="CONSTITUTION_CONTRADICTION",
                        severity="high",
                        path=fpath,
                        line=lineno,
                        contradicting_clause=stripped,
                        explanation="Diff adds a hardcoded numeric org/topology mandate.",
                        suggested_root_collapse=(
                            "Replace numeric org mandates with factual risk/coupling signals."
                        ),
                        engine="deterministic_structural_probe",
                    )
                )
    return violations


def run_determinism_collapse_audit(
    repo_root: Path | str = ".",
    *,
    scan_paths: Sequence[str] | None = None,
    mode: str = "auto",
    s1_client: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    s2_client: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    max_candidates: int | None = None,
) -> Any:
    """Lazy wrapper delegating to ``determinism_collapse_auditor.audit_determinism_collapse``."""
    from .determinism_collapse_auditor import audit_determinism_collapse

    return audit_determinism_collapse(
        repo_root=repo_root,
        scan_paths=scan_paths,
        mode=mode,
        s1_client=s1_client,
        s2_client=s2_client,
        max_candidates=max_candidates,
    )


def audit_philosophy_violations(
    repo_root: Path | str = ".",
    *,
    scan_paths: Sequence[str] | None = None,
    mode: str = "auto",
    s1_client: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    s2_client: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    include_determinism_collapse: bool = False,
) -> PhilosophyAuditReportV1:
    """Run the Programs-vs-Intelligence Philosophy & Contradiction Auditor on ``repo_root``."""
    norm_mode = str(mode or "auto").strip().lower()
    if norm_mode not in {"auto", "offline", "live"}:
        raise ValueError(f"unsupported mode {mode!r}; expected auto, offline, or live")

    root = Path(repo_root).resolve()
    py_files = _iter_python_files(root, scan_paths=scan_paths)

    raw_candidates: list[dict[str, Any]] = []
    for py_path in py_files:
        raw_candidates.extend(_extract_python_candidates(py_path, root))

    constitution_candidates, constitution_files_count = _extract_constitution_clauses(root)
    raw_candidates.extend(constitution_candidates)

    in_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST", "").strip())
    allow_live_in_pytest = os.environ.get("FRACTALPUS_ALLOW_LIVE_JEV_IN_PYTEST", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    auto_live_allowed = (not in_pytest) or allow_live_in_pytest

    use_s1 = s1_client is not None or (
        norm_mode == "live" or (norm_mode == "auto" and auto_live_allowed and _has_jev_key())
    )
    use_s2 = s2_client is not None or (
        norm_mode == "live"
        or (
            norm_mode == "auto"
            and auto_live_allowed
            and _has_openrouter_key()
        )
    )
    active_s1 = s1_client if s1_client is not None else (_default_s1_jev_client if use_s1 else None)
    active_s2 = s2_client if s2_client is not None else (_default_s2_openrouter_client if use_s2 else None)

    s1_invoked = False
    s2_invoked = False
    fallback_reasons: list[str] = []
    final_violations: list[PhilosophyViolationV1] = []

    for cand in raw_candidates:
        kind = str(cand["kind"])
        severity = str(cand["severity"])
        explanation = str(cand["explanation"])
        suggested = str(cand["suggested_root_collapse"])
        confidence = 0.85
        cand_s1_used = False
        cand_s2_used = False
        keep = True

        if active_s1 is not None:
            try:
                s1_res = active_s1(cand)
                s1_invoked = True
                cand_s1_used = True
                if not bool(s1_res.get("is_violation", True)):
                    keep = False
                else:
                    s1_kind = str(s1_res.get("kind") or kind)
                    if s1_kind in VIOLATION_KINDS:
                        kind = s1_kind
                    confidence = float(s1_res.get("confidence", confidence) or confidence)
            except Exception as exc:
                fallback_reasons.append(f"s1_fallback:{type(exc).__name__}:{exc}")

        if keep and active_s2 is not None:
            try:
                s2_res = active_s2(cand)
                s2_invoked = True
                cand_s2_used = True
                if not bool(s2_res.get("is_violation", True)):
                    keep = False
                else:
                    s2_kind = str(s2_res.get("kind") or kind)
                    if s2_kind in VIOLATION_KINDS:
                        kind = s2_kind
                    s2_sev = str(s2_res.get("severity") or severity)
                    if s2_sev in SEVERITIES:
                        severity = s2_sev
                    if s2_res.get("explanation"):
                        explanation = str(s2_res["explanation"])
                    if s2_res.get("suggested_root_collapse"):
                        suggested = str(s2_res["suggested_root_collapse"])
                    confidence = float(s2_res.get("confidence", confidence) or confidence)
            except Exception as exc:
                fallback_reasons.append(f"s2_fallback:{type(exc).__name__}:{exc}")

        if not keep:
            continue

        if cand_s1_used and cand_s2_used:
            cand_engine = "jev_s1+s2_openrouter"
        elif cand_s1_used:
            cand_engine = "jev_s1"
        elif cand_s2_used:
            cand_engine = "s2_openrouter"
        else:
            cand_engine = "deterministic_structural_probe"

        final_violations.append(
            PhilosophyViolationV1(
                kind=kind,
                severity=severity,
                path=str(cand["path"]),
                line=int(cand["line"]),
                contradicting_clause=str(cand["contradicting_clause"]),
                explanation=explanation,
                suggested_root_collapse=suggested,
                engine=cand_engine,
                confidence=confidence,
            )
        )

    if s1_invoked and s2_invoked:
        report_engine = "jev_s1+s2_openrouter"
    elif s1_invoked:
        report_engine = "jev_s1"
    elif s2_invoked:
        report_engine = "s2_openrouter"
    else:
        report_engine = "deterministic_structural_probe"

    counts = {k: 0 for k in VIOLATION_KINDS}
    for v in final_violations:
        counts[v.kind] = counts.get(v.kind, 0) + 1

    receipts: dict[str, Any] = {
        "mode": norm_mode,
        "jev_s1_invoked": s1_invoked,
        "s2_openrouter_invoked": s2_invoked,
        "fallback_reasons": list(dict.fromkeys(fallback_reasons)),
    }
    if include_determinism_collapse:
        det_report = run_determinism_collapse_audit(
            repo_root=root,
            scan_paths=scan_paths,
            mode=norm_mode,
        )
        receipts["determinism_collapse_report"] = det_report.to_dict()

    return PhilosophyAuditReportV1(
        schema_version=SCHEMA_VERSION,
        generated_at=_utc_now_iso(),
        repo_root=str(root),
        engine=report_engine,
        files_scanned=len(py_files) + constitution_files_count,
        violations=tuple(final_violations),
        counts_by_kind=counts,
        receipts=receipts,
    )


__all__ = [
    "OPENROUTER_FLOOR_MODEL",
    "PhilosophyAuditReportV1",
    "PhilosophyViolationV1",
    "SCHEMA_VERSION",
    "SEVERITIES",
    "VIOLATION_KINDS",
    "audit_philosophy_diff",
    "audit_philosophy_violations",
    "run_determinism_collapse_audit",
]
