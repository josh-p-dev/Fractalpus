"""3-Gear Determinism-Collapse Detector Auditor Cell.

Enforces the Founder Axiom:
  "Regex is dead, long live Regex."

Flags pure-Python regex monoliths performing semantic judgment (doc truth /
contradiction checks, shell command intent matching, real-scar vs noise
filtering, CI root-cause classification, slop/theater judgment, scope /
epistemic calibration, routing/handoff synthesis) WITHOUT delegating semantic
gating to System-1 (Jev) and structured synthesis to System-2 (OpenRouter).

Explicitly preserves legitimate lexical System-0 regex (SemVer validation,
``<!-- FRACTALPUS:AUTOGEN -->`` marker spans, counting CLI commands/skills/
letters, SHA-256 digests, URL/path extraction, and hard secret/path walls).

Pipeline:
  - System-0 (deterministic AST/facts, <5ms per file): counts ``re.*`` and
    compiled regex calls, detects S1 (Jev), S2 (OpenRouter), and SmartScript v2
    delegation sites, separates lexical S0 signals from semantic judgment
    signals, and emits candidates only when semantic signals dominate without
    full S1+S2 delegation.
  - System-1 (hosted Jev via ``fractalpus.jev_adapter.ask_pack``): ``noul``
    (``is_determinism_collapse``) + ``choice`` (``DETERMINISM_COLLAPSE`` |
    ``LEGITIMATE_LEXICAL_S0`` | ``ALREADY_3_GEAR``) + ``score``
    (``severity_score``).
  - System-2 (``OpenRouterClient`` floor route): actionable 3-Gear migration
    plan (``s0_keep``, ``s1_jev_gate``, ``s2_openrouter_synth``,
    ``portal_dag_sketch``, ``explanation``, ``severity``, ``confidence``).
  - Honest receipts: records exact mode, invocation flags, ``jev_call_ids``,
    ``openrouter_models``, ``openrouter_cache_hits``, ``fallback_reasons``, and
    ``s0_elapsed_ms``.
"""

from __future__ import annotations

import argparse
import ast
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "DeterminismCollapseReportV1"
DETERMINISM_COLLAPSE_KIND = "DETERMINISM_COLLAPSE"
SEVERITIES: tuple[str, ...] = ("critical", "high", "medium", "low")
CHOICE_LABELS: tuple[str, ...] = (
    "DETERMINISM_COLLAPSE",
    "LEGITIMATE_LEXICAL_S0",
    "ALREADY_3_GEAR",
)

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


def _walk_files(base_dir: Path, *, suffix: str | None = None) -> list[Path]:
    """Walk ``base_dir`` top-down, pruning ``_SKIP_DIRS`` before descending."""
    results: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(base_dir, topdown=True):
        dirnames[:] = [d for d in sorted(dirnames) if d not in _SKIP_DIRS]
        for fname in sorted(filenames):
            if suffix is not None and not fname.endswith(suffix):
                continue
            results.append(Path(dirpath) / fname)
    return results

_REGEX_METHODS: frozenset[str] = frozenset(
    {
        "compile",
        "search",
        "match",
        "fullmatch",
        "findall",
        "finditer",
        "sub",
        "subn",
        "split",
    }
)

_S1_JEV_MARKERS: tuple[str, ...] = (
    "jev_adapter",
    "ask_pack",
    "MODEL_SLUG_JEV",
    "jev_s1",
)
_S2_OPENROUTER_MARKERS: tuple[str, ...] = (
    "OpenRouterClient",
    "ask_json",
    "embedded_s2",
)
_SMARTSCRIPT_V2_MARKERS: tuple[str, ...] = (
    "smartscript.v2",
    ".portal.json",
    "auto_composer",
)

# Legitimate lexical S0 signals that MUST NEVER be flagged as determinism collapse.
_LEXICAL_S0_PATTERNS: dict[str, tuple[str, ...]] = {
    "semver": (
        "semver",
        r"\d+\.\d+\.\d+",
        r"\d+\\\.\d+\\\.\d+",
        "semantic_version",
        "version_re",
        "pep440",
    ),
    "autogen_marker": (
        "fractalpus:autogen",
        "fractalpus:managed",
        "<!-- fractalpus",
        "autogen:start",
        "autogen:end",
        "managed:start",
        "managed:end",
    ),
    "counting": (
        "count_command",
        "count_skill",
        "count_letter",
        "cli_command_count",
        "word_count",
        "skill_count",
    ),
    "hash_digest": (
        "sha256",
        "sha-256",
        "sha512",
        "hexdigest",
        "[0-9a-f]{64}",
        "[a-f0-9]{64}",
        "[0-9a-f]{40}",
        "[a-f0-9]{40}",
    ),
    "url_path_extract": (
        "https?://",
        "http://",
        "https://",
        "url_re",
        "extract_url",
        "path_extract",
        "file://",
        "github.com/",
    ),
    "secret_path_wall": (
        "redact",
        "secret_pattern",
        "_secret",
        "api_key",
        "apikey",
        "private_key",
        "bearer",
        "sk-",
        "ghp_",
        "github_pat_",
        "aiza",
        "xoxb-",
        "password",
        "credential",
        "user_home",
        "c:\\\\users",
        "/users/",
        "/home/",
        "forbidden_path",
    ),
}

# Semantic judgment categories where regex monoliths represent Determinism Collapse.
_SEMANTIC_CATEGORY_TOKENS: dict[str, tuple[str, ...]] = {
    "doc_truth_contradiction": (
        "contradict",
        "doc_truth",
        "constitution",
        "mandate",
        "anti_cap",
        "principle",
        "policy_violat",
        "drift",
        "stale_doc",
        "clause",
        "disagree",
        "inconsistent",
    ),
    "shell_intent": (
        "shell_intent",
        "command_intent",
        "destructive",
        "rm -rf",
        "rm\\s+-rf",
        "force_push",
        "force-push",
        "git push",
        "git\\s+push",
        "shell_cmd",
        "dangerous_cmd",
        "bash_cmd",
        "powershell",
        "drop table",
        "truncate table",
    ),
    "scar_vs_noise": (
        "scar",
        "noise",
        "flaky",
        "transient",
        "real_scar",
        "signal_vs_noise",
        "postmortem",
        "lesson_extract",
        "dedup_noise",
        "benign",
    ),
    "ci_root_cause": (
        "root_cause",
        "ci_fail",
        "ci_root",
        "failure_class",
        "error_class",
        "traceback",
        "build_fail",
        "test_fail",
        "culprit",
        "diagnos",
        "regression_cause",
    ),
    "slop_theater": (
        "slop",
        "theater",
        "theatre",
        "hollow",
        "boilerplate",
        "placeholder_ratio",
        "quality_judge",
        "substance",
        "fluff",
        "buzzword",
        "ceremony",
        "mock_theater",
    ),
    "scope_epistemic": (
        "epistemic",
        "honesty_ladder",
        "calibration",
        "verified_live",
        "intended_vs",
        "overclaim",
        "hedge",
        "certainty",
        "scope_creep",
        "confidence_level",
        "truth_claim",
    ),
    "routing_handoff": (
        "routing",
        "handoff",
        "dispatch",
        "escalat",
        "topology_route",
        "sniper_route",
        "synthesis",
        "summarize_handoff",
        "delegate_to",
        "route_decision",
        "triage_route",
    ),
}

# Semantic-bearing regex literal fragments (words commonly used inside semantic regexes).
_SEMANTIC_REGEX_HINTS: tuple[str, ...] = (
    "never",
    "always",
    "must",
    "shall",
    "forbid",
    "ban",
    "mandate",
    "require",
    "contradict",
    "violat",
    "root.?cause",
    "flak",
    "transient",
    "timeout",
    "oom",
    "slop",
    "theater",
    "theatre",
    "placeholder",
    "todo",
    "mock",
    "verified",
    "intended",
    "claimed",
    "escalat",
    "handoff",
    "route",
    "dispatch",
    "destructive",
    "rm\\s+-",
    "force.?push",
    "drop\\s+table",
    "scar",
    "noise",
    "benign",
)


def _resolve_openrouter_floor_model() -> str:
    """Resolve OpenRouter floor model slug from the single source of truth."""
    from fractalpus.intel.openrouter_client import OPENROUTER_DEEPSEEK_V41_1214_MODEL

    base = str(OPENROUTER_DEEPSEEK_V41_1214_MODEL).strip()
    return base if base.endswith(":floor") else f"{base}:floor"


def _resolve_jev_model() -> str:
    """Dynamically resolve the hosted Jev model slug without hardcoded literals."""
    try:
        from fractalpus import config_loader as _cfg_loader

        slug = getattr(_cfg_loader, "MODEL_SLUG_JEV_1_16_0", None)
        if isinstance(slug, str) and slug.strip():
            return slug.strip()
        load_cfg = getattr(_cfg_loader, "load_config", None)
        if callable(load_cfg):
            cfg = load_cfg()
            if isinstance(cfg, Mapping):
                jev_cfg = cfg.get("jev")
                if isinstance(jev_cfg, Mapping):
                    cfg_model = jev_cfg.get("model")
                    if isinstance(cfg_model, str) and cfg_model.strip():
                        return cfg_model.strip()
    except Exception:
        pass

    from fractalpus import jev_adapter as _ja

    return str(getattr(_ja, "DEFAULT_MODEL", "")).strip()


OPENROUTER_FLOOR_MODEL: str = _resolve_openrouter_floor_model()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_severity(raw: Any, fallback: str = "medium") -> str:
    val = str(raw or "").strip().lower()
    return val if val in SEVERITIES else fallback


def _severity_from_score(score: Any, fallback: str = "medium") -> str:
    try:
        num = float(score)
    except (TypeError, ValueError):
        return fallback
    if num >= 0.85:
        return "critical"
    if num >= 0.65:
        return "high"
    if num >= 0.40:
        return "medium"
    return "low"


def _merge_line_spans(lines: Sequence[int]) -> tuple[tuple[int, int], ...]:
    if not lines:
        return ()
    ordered = sorted(set(int(ln) for ln in lines if ln > 0))
    if not ordered:
        return ()
    spans: list[tuple[int, int]] = []
    start = prev = ordered[0]
    for ln in ordered[1:]:
        if ln <= prev + 2:
            prev = ln
        else:
            spans.append((start, prev))
            start = prev = ln
    spans.append((start, prev))
    return tuple(spans)


def _extract_string_literal(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for item in node.values:
            if isinstance(item, ast.Constant) and isinstance(item.value, str):
                parts.append(item.value)
        return "".join(parts) if parts else None
    return None


def _classify_lexical_s0(text_lower: str) -> list[str]:
    hits: list[str] = []
    for label, tokens in _LEXICAL_S0_PATTERNS.items():
        if any(tok in text_lower for tok in tokens):
            hits.append(label)
    return hits


def _classify_semantic_categories(text_lower: str) -> list[str]:
    hits: list[str] = []
    for cat, tokens in _SEMANTIC_CATEGORY_TOKENS.items():
        if any(tok in text_lower for tok in tokens):
            hits.append(cat)
    return hits


def _is_semantic_regex_pattern(pattern_lower: str) -> bool:
    if _classify_lexical_s0(pattern_lower):
        return False
    if _classify_semantic_categories(pattern_lower):
        return True
    return any(hint in pattern_lower for hint in _SEMANTIC_REGEX_HINTS)


def _build_default_migration_plan(facts: Mapping[str, Any]) -> dict[str, Any]:
    cats = list(facts.get("semantic_categories") or ())
    cat_desc = ", ".join(cats) if cats else "semantic classification"
    lex_count = int(facts.get("lexical_s0_count") or 0)
    s0_keep = (
        f"Keep {lex_count} lexical S0 regex check(s) (hashes, SemVer, markers, URLs, secret/path walls) "
        "and AST/string extraction strictly deterministic."
        if lex_count > 0
        else "Keep structural extraction, tokenization, and hard lexical safety/path walls in System-0."
    )
    return {
        "s0_keep": s0_keep,
        "s1_jev_gate": (
            f"Replace regex monolith for [{cat_desc}] with a hosted Jev S1 ask_pack "
            "(noul gate + choice label + severity score)."
        ),
        "s2_openrouter_synth": (
            f"Invoke OpenRouterClient (default_model={OPENROUTER_FLOOR_MODEL}, cache_enabled=True) "
            "only on flagged S1 positives to emit structured rationale and remediation."
        ),
        "portal_dag_sketch": "S0_extract_facts -> S1_jev_gate(ask_pack) -> [if flagged] S2_openrouter_synth -> report",
    }


@dataclass(frozen=True)
class DeterminismCollapseFindingV1:
    """Single Determinism-Collapse finding produced by the 3-Gear auditor cell."""

    kind: str
    severity: str
    path: str
    line_spans: tuple[tuple[int, int], ...]
    regex_count: int
    lexical_s0_count: int
    semantic_signal_count: int
    semantic_categories: tuple[str, ...]
    has_s1_jev: bool
    has_s2_openrouter: bool
    has_smartscript_v2: bool
    explanation: str
    migration_plan: dict[str, Any] = field(default_factory=dict)
    engine: str = "deterministic_structural_probe"
    confidence: float = 0.85
    jev_call_id: str | None = None
    openrouter_model: str | None = None
    cache_hit: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "severity": self.severity,
            "path": self.path,
            "line_spans": [[int(a), int(b)] for a, b in self.line_spans],
            "regex_count": int(self.regex_count),
            "lexical_s0_count": int(self.lexical_s0_count),
            "semantic_signal_count": int(self.semantic_signal_count),
            "semantic_categories": list(self.semantic_categories),
            "has_s1_jev": bool(self.has_s1_jev),
            "has_s2_openrouter": bool(self.has_s2_openrouter),
            "has_smartscript_v2": bool(self.has_smartscript_v2),
            "explanation": self.explanation,
            "migration_plan": dict(self.migration_plan),
            "engine": self.engine,
            "confidence": float(self.confidence),
            "jev_call_id": self.jev_call_id,
            "openrouter_model": self.openrouter_model,
            "cache_hit": self.cache_hit,
        }


@dataclass(frozen=True)
class DeterminismCollapseReportV1:
    """Report returned by ``audit_determinism_collapse``."""

    schema_version: str
    generated_at: str
    repo_root: str
    engine: str
    files_scanned: int
    candidates_evaluated: int
    findings: tuple[DeterminismCollapseFindingV1, ...]
    counts_by_severity: dict[str, int]
    receipts: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "generated_at": self.generated_at,
            "repo_root": self.repo_root,
            "engine": self.engine,
            "files_scanned": int(self.files_scanned),
            "candidates_evaluated": int(self.candidates_evaluated),
            "findings": [f.to_dict() for f in self.findings],
            "counts_by_severity": dict(self.counts_by_severity),
            "receipts": dict(self.receipts),
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)


def _collect_delegation_markers(tree: ast.AST, source: str) -> tuple[bool, bool, bool]:
    """Detect exact import/call-site presence of S1 Jev, S2 OpenRouter, and SmartScript v2."""
    identifiers: set[str] = set()
    str_literals: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                identifiers.add(alias.name)
                if alias.asname:
                    identifiers.add(alias.asname)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                identifiers.add(node.module)
            for alias in node.names:
                identifiers.add(alias.name)
                if alias.asname:
                    identifiers.add(alias.asname)
        elif isinstance(node, ast.Name):
            identifiers.add(node.id)
        elif isinstance(node, ast.Attribute):
            identifiers.add(node.attr)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            str_literals.append(node.value)

    id_blob = " ".join(identifiers)
    has_s1_jev = any(marker in id_blob for marker in _S1_JEV_MARKERS) or any(
        marker in source for marker in ("MODEL_SLUG_JEV", "jev_adapter", "ask_pack(", "jev_s1")
    )
    has_s2_openrouter = any(marker in id_blob for marker in _S2_OPENROUTER_MARKERS) or any(
        marker in source for marker in ("OpenRouterClient", "ask_json(", "embedded_s2")
    )
    has_smartscript_v2 = any(
        marker in lit for lit in str_literals for marker in _SMARTSCRIPT_V2_MARKERS
    ) or any(marker in id_blob for marker in ("auto_composer",))
    return has_s1_jev, has_s2_openrouter, has_smartscript_v2


def scan_python_determinism_facts(
    path: Path | str,
    repo_root: Path | str = ".",
) -> dict[str, Any]:
    """System-0 deterministic AST fact extractor for a single Python file."""
    file_path = Path(path).resolve()
    root = Path(repo_root).resolve()
    try:
        rel_path = file_path.relative_to(root).as_posix()
    except ValueError:
        rel_path = file_path.as_posix()

    base_facts: dict[str, Any] = {
        "path": rel_path,
        "abs_path": str(file_path),
        "regex_count": 0,
        "compiled_regex_vars": [],
        "regex_lines": [],
        "line_spans": [],
        "lexical_s0_signals": [],
        "lexical_s0_count": 0,
        "semantic_judgment_signals": [],
        "semantic_categories": [],
        "semantic_signal_count": 0,
        "semantic_regex_hits": 0,
        "sample_patterns": [],
        "has_s1_jev": False,
        "has_s2_openrouter": False,
        "has_smartscript_v2": False,
        "is_candidate": False,
        "parse_error": None,
    }

    try:
        source = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        base_facts["parse_error"] = f"read_error:{type(exc).__name__}"
        return base_facts

    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError as exc:
        base_facts["parse_error"] = f"syntax_error:{exc.lineno}"
        return base_facts

    # Track `import re` aliases and `from re import compile/search/...` bindings.
    re_aliases: set[str] = set()
    direct_re_funcs: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "re":
                    re_aliases.add(alias.asname or "re")
        elif isinstance(node, ast.ImportFrom) and node.module == "re":
            for alias in node.names:
                if alias.name in _REGEX_METHODS:
                    direct_re_funcs.add(alias.asname or alias.name)

    def _is_re_call(call: ast.Call) -> str | None:
        func = call.func
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            if func.value.id in re_aliases and func.attr in _REGEX_METHODS:
                return func.attr
        elif isinstance(func, ast.Name) and func.id in direct_re_funcs:
            return func.id
        return None

    # Pass 1: identify compiled regex variable names (module-level and local).
    compiled_vars: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            has_compile = any(
                isinstance(sub, ast.Call) and _is_re_call(sub) == "compile"
                for sub in ast.walk(node.value)
            )
            if has_compile:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        compiled_vars.add(target.id)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            has_compile = any(
                isinstance(sub, ast.Call) and _is_re_call(sub) == "compile"
                for sub in ast.walk(node.value)
            )
            if has_compile and isinstance(node.target, ast.Name):
                compiled_vars.add(node.target.id)

    # Map each node's parent function/assignment name for contextual classification.
    context_map: dict[int, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.walk(node):
                context_map[id(child)] = node.name
        elif isinstance(node, ast.Assign):
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if names:
                ctx_name = names[0]
                for child in ast.walk(node.value):
                    context_map.setdefault(id(child), ctx_name)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            for child in ast.walk(node.value):
                context_map.setdefault(id(child), node.target.id)

    source_lines = source.splitlines()
    regex_lines: list[int] = []
    regex_count = 0
    lexical_s0_signals: set[str] = set()
    lexical_s0_count = 0
    semantic_categories: set[str] = set()
    semantic_judgment_signals: list[str] = []
    semantic_regex_hits = 0
    sample_patterns: list[str] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        re_method = _is_re_call(node)
        compiled_method: str | None = None
        if re_method is None and isinstance(node.func, ast.Attribute):
            if isinstance(node.func.value, ast.Name) and node.func.value.id in compiled_vars:
                if node.func.attr in _REGEX_METHODS:
                    compiled_method = node.func.attr
            elif isinstance(node.func.value, ast.Name) and (
                node.func.value.id.upper().endswith("_RE")
                or node.func.value.id.lower().endswith("_re")
                or node.func.value.id.lower().endswith("_pattern")
            ):
                if node.func.attr in _REGEX_METHODS:
                    compiled_method = node.func.attr

        if re_method is None and compiled_method is None:
            continue

        regex_count += 1
        lineno = int(getattr(node, "lineno", 0) or 0)
        if lineno > 0:
            regex_lines.append(lineno)

        pat_str = _extract_string_literal(node.args[0]) if node.args else None
        if pat_str and len(sample_patterns) < 12 and pat_str not in sample_patterns:
            sample_patterns.append(pat_str[:160])

        ctx_name = context_map.get(id(node), "")
        line_text = source_lines[lineno - 1] if 0 < lineno <= len(source_lines) else ""
        combined_lower = f"{pat_str or ''} {ctx_name} {line_text}".lower()

        lex_hits = _classify_lexical_s0(combined_lower)
        pat_lex_hits = _classify_lexical_s0((pat_str or "").lower()) if pat_str else []
        sem_hits = _classify_semantic_categories(combined_lower)
        pat_is_semantic = bool(pat_str and _is_semantic_regex_pattern(pat_str.lower()))

        if pat_lex_hits or (lex_hits and not sem_hits and not pat_is_semantic):
            lexical_s0_count += 1
            lexical_s0_signals.update(pat_lex_hits or lex_hits)
            continue

        if sem_hits:
            semantic_categories.update(sem_hits)
            semantic_regex_hits += 1
            sig = f"L{lineno}:{'+'.join(sem_hits)}"
            if pat_str:
                sig = f"{sig}:{pat_str[:60]}"
            semantic_judgment_signals.append(sig)
        elif pat_is_semantic:
            semantic_regex_hits += 1
            semantic_judgment_signals.append(f"L{lineno}:pattern:{pat_str[:60] if pat_str else ''}")

    # Also detect file/module-level semantic category signals only when regexes exist.
    if regex_count > 0:
        file_context_lower = f"{rel_path} {source[:4000]}".lower()
        module_sem_cats = _classify_semantic_categories(file_context_lower)
        if semantic_regex_hits > 0:
            semantic_categories.update(module_sem_cats)

    has_s1_jev, has_s2_openrouter, has_smartscript_v2 = _collect_delegation_markers(tree, source)
    semantic_signal_count = len(semantic_categories)

    already_delegated = has_s1_jev and has_s2_openrouter
    is_candidate = (
        not already_delegated
        and regex_count > 0
        and (
            semantic_signal_count >= 2
            or (semantic_signal_count >= 1 and semantic_regex_hits >= 3)
        )
    )

    line_spans = _merge_line_spans(regex_lines)
    base_facts.update(
        {
            "regex_count": regex_count,
            "compiled_regex_vars": sorted(compiled_vars),
            "regex_lines": sorted(set(regex_lines)),
            "line_spans": [[a, b] for a, b in line_spans],
            "lexical_s0_signals": sorted(lexical_s0_signals),
            "lexical_s0_count": lexical_s0_count,
            "semantic_judgment_signals": semantic_judgment_signals,
            "semantic_categories": sorted(semantic_categories),
            "semantic_signal_count": semantic_signal_count,
            "semantic_regex_hits": semantic_regex_hits,
            "sample_patterns": sample_patterns,
            "has_s1_jev": has_s1_jev,
            "has_s2_openrouter": has_s2_openrouter,
            "has_smartscript_v2": has_smartscript_v2,
            "is_candidate": is_candidate,
        }
    )
    return base_facts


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
    """Live hosted Jev S1 gate via ``fractalpus.jev_adapter.ask_pack``."""
    from fractalpus import jev_adapter as _ja

    model_slug = _resolve_jev_model()
    questions = [
        {
            "id": "is_determinism_collapse",
            "type": "noul",
            "instructions": (
                "Does this Python file suffer from Determinism Collapse: using pure-Python "
                "regex monoliths to make semantic judgments (doc truth/contradictions, shell "
                "intent, scar vs noise, CI root cause, slop/theater, scope/epistemic calibration, "
                "or routing/handoff synthesis) without delegating to System-1 (Jev) and "
                "System-2 (OpenRouter)?"
            ),
        },
        {
            "id": "classification",
            "type": "choice",
            "instructions": "Classify the file strictly into one of the three choices.",
            "criteria": {
                "DETERMINISM_COLLAPSE": "Regex monolith performing semantic judgment without S1+S2 delegation.",
                "LEGITIMATE_LEXICAL_S0": "Pure lexical S0 regex (SemVer, markers, hashes, counts, URLs, secret/path walls).",
                "ALREADY_3_GEAR": "Already delegates semantic judgment to System-1 (Jev) and System-2 (OpenRouter).",
            },
        },
        {
            "id": "severity_score",
            "type": "score",
            "instructions": "Rate the severity of the determinism collapse from 0 (none) to 4 (critical).",
            "criteria": [
                "0: No determinism collapse; pure lexical/structural S0 regex only.",
                "1: Minor semantic regex with low blast radius or isolated helper.",
                "2: Moderate semantic regex classification without S1/S2 delegation.",
                "3: High severity; multi-category semantic regex monolith used by callers.",
                "4: Critical; core repo-wide semantic judgment collapsed into pure regex.",
            ],
        },
    ]
    decision = _ja.ask_pack(
        dict(candidate),
        questions,
        model=model_slug,
        caller_scope="fractalpus.auditor_cells.determinism_collapse_auditor",
        emit_receipt=True,
    )
    if getattr(decision, "status", None) != "ok":
        detail = getattr(decision, "fallback_reason", None) or getattr(decision, "error_code", None)
        suffix = f":{detail}" if detail else ""
        raise RuntimeError(f"jev_s1_unavailable:{getattr(decision, 'status', 'unknown')}{suffix}")
    answers = getattr(decision, "answer", None)
    if not isinstance(answers, Mapping):
        raise RuntimeError("jev_s1_unstructured_answer")

    raw_flag = answers.get("is_determinism_collapse")
    if isinstance(raw_flag, bool):
        is_collapse = raw_flag
    elif isinstance(raw_flag, (int, float)):
        is_collapse = float(raw_flag) >= 0.5
    else:
        s_flag = str(raw_flag or "").strip().lower()
        try:
            is_collapse = float(s_flag) >= 0.5
        except ValueError:
            is_collapse = s_flag in {"yes", "true", "1"}

    choice = str(answers.get("classification") or "DETERMINISM_COLLAPSE").strip()
    if choice not in CHOICE_LABELS:
        choice = "DETERMINISM_COLLAPSE" if is_collapse else "LEGITIMATE_LEXICAL_S0"

    return {
        "is_determinism_collapse": is_collapse and choice == "DETERMINISM_COLLAPSE",
        "classification": choice,
        "severity_score": answers.get("severity_score"),
        "confidence": float(getattr(decision, "confidence", 0.85) or 0.85),
        "jev_call_id": getattr(decision, "call_id", None),
        "jev_model": getattr(decision, "answered_model", model_slug) or model_slug,
    }


_FORBIDDEN_PATH_TOKENS: tuple[str, ...] = (
    ".env",
    "credentials",
    "secrets.json",
    "secret",
    ".pem",
    ".key",
    ".pfx",
    ".p12",
    "id_rsa",
    "id_ed25519",
    ".ops/captures",
    "captures/",
)

_S2_TOOL_MANIFEST: tuple[dict[str, Any], ...] = (
    {
        "tool": "read_file",
        "args": {"path": "repo-relative path", "start_line": "optional int", "end_line": "optional int"},
        "description": "Read a non-secret file inside repo_root (line-sliced optionally).",
    },
    {
        "tool": "search_code",
        "args": {"query": "substring or regex", "path_prefix": "optional repo-relative prefix"},
        "description": "Search across fractalpus/, scripts/, and tests/ for references or patterns.",
    },
    {
        "tool": "list_files",
        "args": {"path_prefix": "optional repo-relative directory prefix"},
        "description": "List non-secret files under a directory inside repo_root.",
    },
    {
        "tool": "git_log",
        "args": {"path": "optional repo-relative path", "limit": "optional int (default 5)"},
        "description": "Read recent git commit one-liners for the repository or a specific file.",
    },
)


def _is_forbidden_readonly_path(rel_posix: str) -> bool:
    low = rel_posix.lower().replace("\\", "/")
    parts = [p for p in low.split("/") if p]
    if any(p == "env" or p.startswith(".env") for p in parts):
        return True
    if any(part in _SKIP_DIRS for part in parts):
        return True
    return any(tok in low for tok in _FORBIDDEN_PATH_TOKENS)


def _safe_resolve_under_root(repo_root: Path, rel_path: str) -> Path | None:
    if not rel_path or not isinstance(rel_path, str):
        return None
    root = repo_root.resolve()
    raw = rel_path.replace("\\", "/").strip()
    if raw.startswith("/") or (len(raw) >= 2 and raw[1] == ":"):
        candidate = Path(raw).resolve()
    else:
        candidate = (root / raw).resolve()
    try:
        rel = candidate.relative_to(root).as_posix()
    except ValueError:
        return None
    if _is_forbidden_readonly_path(rel):
        return None
    return candidate


def _safe_git_log(repo_root: Path, rel_path: str | None = None, limit: int = 5) -> str:
    safe_limit = max(1, min(int(limit or 5), 25))
    cmd = ["git", "-C", str(repo_root), "log", "-n", str(safe_limit), "--oneline"]
    if rel_path:
        clean_rel = str(rel_path).replace("\\", "/").strip()
        if clean_rel:
            cmd.extend(["--", clean_rel])
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode != 0:
            return f"git_log_unavailable: exit={proc.returncode}"
        out = (proc.stdout or "").strip()
        return out or "(no commits)"
    except Exception as exc:
        return f"git_log_unavailable: {type(exc).__name__}"


def _resolve_local_module_path(repo_root: Path, module_name: str, current_file: Path) -> Path | None:
    if not module_name:
        return None
    parts = [p for p in module_name.split(".") if p]
    if not parts:
        return None
    candidates: list[Path] = []
    rel_base = repo_root.joinpath(*parts)
    candidates.append(rel_base.with_suffix(".py"))
    candidates.append(rel_base / "__init__.py")
    if len(parts) == 1:
        candidates.append((current_file.parent / parts[0]).with_suffix(".py"))
        candidates.append((repo_root / "scripts" / parts[0]).with_suffix(".py"))
    for cand in candidates:
        try:
            resolved = cand.resolve()
            rel = resolved.relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            continue
        if resolved.is_file() and not _is_forbidden_readonly_path(rel):
            return resolved
    return None


def _collect_architectural_context(
    repo_root: Path,
    rel_path: str,
    facts: Mapping[str, Any],
) -> dict[str, Any]:
    """Gather rich architectural context for System-2 instead of blind single-file snippets."""
    root = Path(repo_root).resolve()
    target_path = _safe_resolve_under_root(root, rel_path)
    context_files: list[str] = []

    target_source = ""
    if target_path is not None and target_path.is_file():
        try:
            target_source = target_path.read_text(encoding="utf-8", errors="replace")
            context_files.append(target_path.relative_to(root).as_posix())
        except OSError:
            target_source = ""

    module_stem = Path(rel_path).stem
    dotted_stem = rel_path[:-3].replace("/", ".") if rel_path.endswith(".py") else rel_path.replace("/", ".")

    # Caller / import neighborhood across fractalpus/ and scripts/.
    callers: list[dict[str, Any]] = []
    if module_stem and module_stem != "__init__":
        for base_name in ("fractalpus", "scripts"):
            base_dir = root / base_name
            if not base_dir.is_dir():
                continue
            for py_file in _walk_files(base_dir, suffix=".py"):
                try:
                    py_rel = py_file.relative_to(root).as_posix()
                except ValueError:
                    continue
                if py_rel == rel_path or _is_forbidden_readonly_path(py_rel):
                    continue
                try:
                    text = py_file.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if module_stem not in text and dotted_stem not in text:
                    continue
                matching_lines = [
                    {"line": idx, "text": ln.strip()[:160]}
                    for idx, ln in enumerate(text.splitlines(), start=1)
                    if module_stem in ln or dotted_stem in ln
                ]
                if matching_lines:
                    callers.append({"path": py_rel, "refs": matching_lines[:8]})
                    if py_rel not in context_files:
                        context_files.append(py_rel)

    # Callees: resolved local modules imported by the target file.
    callees: list[dict[str, Any]] = []
    seen_callees: set[str] = set()
    if target_source and target_path is not None:
        try:
            tree = ast.parse(target_source, filename=rel_path)
            imported_modules: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        imported_modules.append(alias.name)
                elif isinstance(node, ast.ImportFrom):
                    if node.level and node.level > 0:
                        pkg_parts = list(target_path.relative_to(root).parts[:-node.level])
                        if node.module:
                            pkg_parts.extend(node.module.split("."))
                        imported_modules.append(".".join(pkg_parts))
                    elif node.module:
                        imported_modules.append(node.module)
            for mod_name in imported_modules:
                resolved = _resolve_local_module_path(root, mod_name, target_path)
                if resolved is None:
                    continue
                callee_rel = resolved.relative_to(root).as_posix()
                if callee_rel == rel_path or callee_rel in seen_callees:
                    continue
                seen_callees.add(callee_rel)
                try:
                    callee_text = resolved.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                callees.append(
                    {
                        "module": mod_name,
                        "path": callee_rel,
                        "source_excerpt": callee_text[:4000],
                        "total_chars": len(callee_text),
                    }
                )
                if callee_rel not in context_files:
                    context_files.append(callee_rel)
        except SyntaxError:
            pass

    # Sibling portal packs in fractalpus/smartscripts/auto_composer_packs/*.portal.json.
    portal_packs: list[dict[str, Any]] = []
    packs_dir = root / "fractalpus" / "smartscripts" / "auto_composer_packs"
    if packs_dir.is_dir():
        for pack_file in sorted(packs_dir.glob("*.portal.json")):
            pack_rel = pack_file.relative_to(root).as_posix()
            if _is_forbidden_readonly_path(pack_rel):
                continue
            try:
                raw = pack_file.read_text(encoding="utf-8", errors="replace")
                parsed = json.loads(raw)
                summary = {
                    "path": pack_rel,
                    "pack_id": parsed.get("pack_id") or pack_file.stem,
                    "schema_version": parsed.get("schema_version"),
                    "node_count": len(parsed.get("nodes") or []) if isinstance(parsed.get("nodes"), list) else 0,
                }
            except Exception:
                summary = {"path": pack_rel, "pack_id": pack_file.stem}
            portal_packs.append(summary)
            if pack_rel not in context_files:
                context_files.append(pack_rel)

    git_history = _safe_git_log(root, rel_path=rel_path, limit=5)

    payload: dict[str, Any] = {
        "target_path": rel_path,
        "facts": dict(facts),
        "target_source": target_source,
        "callers": callers,
        "callees": callees,
        "sibling_portal_packs": portal_packs,
        "git_history": git_history,
        "available_tools": list(_S2_TOOL_MANIFEST),
    }
    serialized_len = len(json.dumps(payload, ensure_ascii=False, default=str))
    payload["context_chars"] = serialized_len
    payload["context_files"] = context_files
    return payload


def _run_readonly_s2_tool(
    repo_root: Path,
    tool_name: str,
    args: Mapping[str, Any] | None = None,
) -> str:
    """Execute a strictly path-jailed read-only exploration tool for System-2."""
    root = Path(repo_root).resolve()
    params = dict(args or {})
    name = str(tool_name or "").strip().lower()

    if name == "read_file":
        raw_path = str(params.get("path") or "").strip()
        resolved = _safe_resolve_under_root(root, raw_path)
        if resolved is None:
            return f"error: forbidden or invalid path {raw_path!r}"
        if not resolved.is_file():
            return f"error: file not found {raw_path!r}"
        try:
            lines = resolved.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            return f"error: read failed ({type(exc).__name__})"
        start = max(1, int(params.get("start_line") or 1))
        end_raw = params.get("end_line")
        end = min(len(lines), int(end_raw)) if end_raw is not None else len(lines)
        if end < start:
            return ""
        numbered = [f"{ln}: {lines[ln - 1]}" for ln in range(start, end + 1)]
        return "\n".join(numbered)

    if name == "search_code":
        query = str(params.get("query") or "")
        if not query:
            return "error: missing query"
        prefix = str(params.get("path_prefix") or "").strip()
        if prefix:
            resolved_dir = _safe_resolve_under_root(root, prefix)
            if resolved_dir is None:
                return f"error: forbidden or invalid path_prefix {prefix!r}"
            roots = [resolved_dir]
        else:
            roots = [root / "fractalpus", root / "scripts", root / "tests"]

        compiled: re.Pattern[str] | None = None
        try:
            compiled = re.compile(query, re.IGNORECASE)
        except re.error:
            compiled = None

        matches: list[str] = []
        for search_root in roots:
            if not search_root.exists():
                continue
            files_iter = [search_root] if search_root.is_file() else _walk_files(search_root)
            for fp in files_iter:
                if not fp.is_file():
                    continue
                try:
                    rel = fp.relative_to(root).as_posix()
                except ValueError:
                    continue
                if _is_forbidden_readonly_path(rel):
                    continue
                if fp.suffix.lower() not in {".py", ".json", ".md", ".toml", ".yaml", ".yml", ".txt"}:
                    continue
                try:
                    text = fp.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                for idx, line in enumerate(text.splitlines(), start=1):
                    hit = bool(compiled.search(line)) if compiled is not None else (query.lower() in line.lower())
                    if hit:
                        matches.append(f"{rel}:{idx}: {line.strip()[:180]}")
        return "\n".join(matches) if matches else "(no matches)"

    if name == "list_files":
        prefix = str(params.get("path_prefix") or "").strip()
        if prefix:
            target = _safe_resolve_under_root(root, prefix)
            if target is None:
                return f"error: forbidden or invalid path_prefix {prefix!r}"
        else:
            target = root
        if not target.exists():
            return f"error: path not found {prefix!r}"
        items: list[str] = []
        iter_paths = [target] if target.is_file() else _walk_files(target)
        for fp in iter_paths:
            if not fp.is_file():
                continue
            try:
                rel = fp.relative_to(root).as_posix()
            except ValueError:
                continue
            if _is_forbidden_readonly_path(rel):
                continue
            items.append(rel)
        return "\n".join(items) if items else "(no files)"

    if name == "git_log":
        raw_path = params.get("path")
        rel_path: str | None = None
        if raw_path:
            resolved = _safe_resolve_under_root(root, str(raw_path))
            if resolved is None:
                return f"error: forbidden or invalid path {raw_path!r}"
            rel_path = resolved.relative_to(root).as_posix()
        limit = int(params.get("limit") or 5)
        return _safe_git_log(root, rel_path=rel_path, limit=limit)

    return f"error: unknown tool {tool_name!r}"


def _try_run_smartscript_agentic_engine(
    candidate: Mapping[str, Any],
    repo_root: Path,
    context: Mapping[str, Any],
    *,
    system_prompt: str,
    model: str,
    max_exploration_turns: int,
) -> Mapping[str, Any] | None:
    """Delegate to the canonical ``SmartScriptAgenticEngine`` when importable.

    Returns ``None`` if ``fractalpus.smartscripts.agentic_engine`` has not yet
    landed on ``main``, allowing the thin fallback shim below to run without
    duplicating the engine contract once the sibling epic merges.
    """
    try:
        from fractalpus.smartscripts.agentic_engine import SmartScriptAgenticEngine
    except ImportError:
        return None

    engine = SmartScriptAgenticEngine(
        repo_root=repo_root,
        default_model=model,
        agent_id="determinism_collapse_auditor",
        max_exploration_turns=max_exploration_turns,
    )
    raw = engine.run(
        task=dict(candidate),
        context=dict(context),
        system_prompt=system_prompt,
    )
    if not isinstance(raw, Mapping):
        return None

    parsed = raw.get("result") if isinstance(raw.get("result"), Mapping) else raw
    return {
        "is_determinism_collapse": bool(parsed.get("is_determinism_collapse", True)),
        "severity": _normalize_severity(parsed.get("severity"), "medium"),
        "explanation": str(parsed.get("explanation") or ""),
        "s0_keep": str(parsed.get("s0_keep") or ""),
        "s1_jev_gate": str(parsed.get("s1_jev_gate") or ""),
        "s2_openrouter_synth": str(parsed.get("s2_openrouter_synth") or ""),
        "portal_dag_sketch": str(parsed.get("portal_dag_sketch") or ""),
        "confidence": float(parsed.get("confidence", 0.85) or 0.85),
        "openrouter_model": str(raw.get("model") or model),
        "cache_hit": bool(raw.get("cache_hit", False)),
        "s2_context_chars": int(raw.get("context_chars", context.get("context_chars") or 0) or 0),
        "s2_context_files": list(raw.get("context_files") or context.get("context_files") or []),
        "s2_tool_calls": list(raw.get("tool_calls") or []),
        "s2_exploration_turns": int(raw.get("exploration_turns", 1) or 1),
    }


def _default_s2_openrouter_client(
    candidate: Mapping[str, Any],
    *,
    repo_root: Path | None = None,
    max_exploration_turns: int | None = None,
) -> Mapping[str, Any]:
    """Live OpenRouter floor-routed S2 synthesis with full architectural context.

    Prefers the canonical ``fractalpus.smartscripts.agentic_engine.SmartScriptAgenticEngine``
    via ``_try_run_smartscript_agentic_engine``. The inline ``_run_readonly_s2_tool``
    exploration loop below is strictly a thin fallback adapter shim used only
    until ``SmartScriptAgenticEngine`` lands on ``main``.
    """
    from fractalpus.intel.openrouter_client import OpenRouterClient

    resolved_root = (
        Path(repo_root).resolve()
        if repo_root is not None
        else Path(str(candidate.get("repo_root") or ".")).resolve()
    )
    rel_path = str(candidate.get("path") or "")
    arch_ctx = _collect_architectural_context(resolved_root, rel_path, candidate)
    s2_context_chars = int(arch_ctx.get("context_chars") or 0)
    s2_context_files = list(arch_ctx.get("context_files") or [])

    if max_exploration_turns is None:
        env_turns = os.environ.get("FRACTALPUS_S2_MAX_EXPLORATION_TURNS", "").strip()
        try:
            turn_budget = int(env_turns) if env_turns else 5
        except ValueError:
            turn_budget = 5
    else:
        turn_budget = int(max_exploration_turns)
    turn_budget = max(1, turn_budget)

    system_prompt = (
        "You are Fractalpus's 3-Gear Determinism-Collapse Auditor. "
        "Apply the Founder Axiom: 'Regex is dead, long live Regex.' "
        "You are given FULL architectural context (target source, callers, callees, sibling portal packs, git history) "
        "and read-only exploration tools (read_file, search_code, list_files, git_log). "
        "Respond with strict JSON in ONE of two shapes:\n"
        '1) Explore more: {"action": "explore", "tool_requests": [{"tool": "<name>", "args": {...}}]}\n'
        '2) Final verdict: {"action": "final", "is_determinism_collapse": bool, '
        '"severity": "critical|high|medium|low", "explanation": str, '
        '"s0_keep": str, "s1_jev_gate": str, "s2_openrouter_synth": str, '
        '"portal_dag_sketch": str, "confidence": 0..1}'
    )

    # Canonical path: delegate to SmartScriptAgenticEngine when available on main.
    canonical_result = _try_run_smartscript_agentic_engine(
        candidate,
        resolved_root,
        arch_ctx,
        system_prompt=system_prompt,
        model=OPENROUTER_FLOOR_MODEL,
        max_exploration_turns=turn_budget,
    )
    if canonical_result is not None:
        return canonical_result

    # Thin fallback adapter shim (used only until SmartScriptAgenticEngine lands on main).
    client = OpenRouterClient(
        default_model=OPENROUTER_FLOOR_MODEL,
        cache_enabled=True,
        auto_provider_routing=True,
        fail_open=False,
        agent_id="determinism_collapse_auditor",
    )
    if not client.has_api_key():
        raise RuntimeError("openrouter_api_key_missing")

    history: list[dict[str, Any]] = [
        {"role": "initial_architectural_context", "content": arch_ctx},
    ]
    executed_tool_calls: list[dict[str, Any]] = []
    exploration_turns = 0
    last_resp: Any = None
    final_parsed: Mapping[str, Any] | None = None
    any_cache_hit = False

    for turn_idx in range(turn_budget):
        exploration_turns = turn_idx + 1
        prompt_payload = {
            "turn": exploration_turns,
            "max_exploration_turns": turn_budget,
            "history": history,
        }
        resp = client.ask_json(
            json.dumps(prompt_payload, ensure_ascii=False, default=str),
            system=system_prompt,
            model=OPENROUTER_FLOOR_MODEL,
        )
        last_resp = resp
        if not getattr(resp, "ok", False):
            raise RuntimeError(f"openrouter_s2_failed:{getattr(resp, 'error', 'unknown')}")
        if bool(getattr(resp, "cache_hit", False)):
            any_cache_hit = True
        parsed = getattr(resp, "parsed_json", None)
        if not isinstance(parsed, Mapping):
            raise RuntimeError("openrouter_s2_invalid_response")

        action = str(parsed.get("action") or "").strip().lower()
        tool_requests = parsed.get("tool_requests")
        if action == "explore" and isinstance(tool_requests, list) and tool_requests and turn_idx + 1 < turn_budget:
            tool_outputs: list[dict[str, Any]] = []
            for req in tool_requests:
                if not isinstance(req, Mapping):
                    continue
                t_name = str(req.get("tool") or "").strip()
                t_args = req.get("args") if isinstance(req.get("args"), Mapping) else {}
                out = _run_readonly_s2_tool(resolved_root, t_name, t_args)
                call_rec = {"tool": t_name, "args": dict(t_args)}
                executed_tool_calls.append(call_rec)
                tool_outputs.append({"tool": t_name, "args": dict(t_args), "output": out})
            history.append({"role": "assistant_explore", "tool_requests": tool_requests})
            history.append({"role": "tool_results", "results": tool_outputs})
            continue

        final_parsed = parsed
        break

    if final_parsed is None:
        raise RuntimeError("openrouter_s2_missing_final_response")

    return {
        "is_determinism_collapse": bool(final_parsed.get("is_determinism_collapse", True)),
        "severity": _normalize_severity(final_parsed.get("severity"), "medium"),
        "explanation": str(final_parsed.get("explanation") or ""),
        "s0_keep": str(final_parsed.get("s0_keep") or ""),
        "s1_jev_gate": str(final_parsed.get("s1_jev_gate") or ""),
        "s2_openrouter_synth": str(final_parsed.get("s2_openrouter_synth") or ""),
        "portal_dag_sketch": str(final_parsed.get("portal_dag_sketch") or ""),
        "confidence": float(final_parsed.get("confidence", 0.85) or 0.85),
        "openrouter_model": getattr(last_resp, "model", OPENROUTER_FLOOR_MODEL) or OPENROUTER_FLOOR_MODEL,
        "cache_hit": any_cache_hit,
        "s2_context_chars": s2_context_chars,
        "s2_context_files": s2_context_files,
        "s2_tool_calls": executed_tool_calls,
        "s2_exploration_turns": exploration_turns,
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
            for p in _walk_files(target, suffix=".py"):
                if "tests" in p.relative_to(repo_root).parts and not scan_paths:
                    continue
                py_files.append(p)
    return py_files


def audit_determinism_collapse(
    repo_root: Path | str = ".",
    *,
    scan_paths: Sequence[str] | None = None,
    mode: str = "auto",
    s1_client: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    s2_client: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    max_candidates: int | None = None,
) -> DeterminismCollapseReportV1:
    """Run the 3-Gear Determinism-Collapse Detector on ``repo_root``."""
    norm_mode = str(mode or "auto").strip().lower()
    if norm_mode not in {"auto", "offline", "live"}:
        raise ValueError(f"unsupported mode {mode!r}; expected auto, offline, or live")

    root = Path(repo_root).resolve()
    py_files = _iter_python_files(root, scan_paths=scan_paths)

    t0 = time.perf_counter()
    candidates: list[dict[str, Any]] = []
    for py_path in py_files:
        facts = scan_python_determinism_facts(py_path, root)
        if facts.get("is_candidate"):
            candidates.append(facts)
    s0_elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    if max_candidates is not None:
        candidates = candidates[: max(0, int(max_candidates))]

    in_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST", "").strip())
    allow_live_in_pytest = os.environ.get("FRACTALPUS_ALLOW_LIVE_JEV_IN_PYTEST", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    auto_live_allowed = (not in_pytest) or allow_live_in_pytest

    if norm_mode == "offline":
        use_s1 = s1_client is not None
        use_s2 = s2_client is not None
    elif norm_mode == "live":
        use_s1 = True
        use_s2 = True
    else:
        use_s1 = s1_client is not None or (auto_live_allowed and _has_jev_key())
        use_s2 = s2_client is not None or (auto_live_allowed and _has_openrouter_key())

    active_s1 = s1_client if s1_client is not None else (_default_s1_jev_client if use_s1 else None)
    active_s2 = (
        s2_client
        if s2_client is not None
        else ((lambda cand: _default_s2_openrouter_client(cand, repo_root=root)) if use_s2 else None)
    )

    s1_invoked = False
    s2_invoked = False
    jev_call_ids: list[str] = []
    openrouter_models: list[str] = []
    openrouter_cache_hits = 0
    s2_context_chars_total = 0
    s2_context_files_seen: set[str] = set()
    s2_tool_calls_count = 0
    s2_exploration_turns_total = 0
    fallback_reasons: list[str] = []
    findings: list[DeterminismCollapseFindingV1] = []

    for cand in candidates:
        sem_cats = tuple(cand.get("semantic_categories") or ())
        sem_count = int(cand.get("semantic_signal_count") or 0)
        severity = "high" if sem_count >= 3 else "medium"
        explanation = (
            f"Regex monolith performs semantic judgment across [{', '.join(sem_cats)}] "
            f"({cand['regex_count']} regex calls, {cand['semantic_regex_hits']} semantic hits) "
            "without delegating to System-1 (Jev) and System-2 (OpenRouter)."
        )
        migration_plan = _build_default_migration_plan(cand)
        confidence = 0.85
        cand_s1_used = False
        cand_s2_used = False
        cand_jev_call_id: str | None = None
        cand_openrouter_model: str | None = None
        cand_cache_hit: bool | None = None
        keep = True

        if active_s1 is not None:
            try:
                s1_res = active_s1(cand)
                s1_invoked = True
                cand_s1_used = True
                raw_call_id = s1_res.get("jev_call_id") or s1_res.get("call_id")
                if raw_call_id:
                    cand_jev_call_id = str(raw_call_id)
                    jev_call_ids.append(cand_jev_call_id)
                classification = str(s1_res.get("classification") or "").strip()
                if classification in {"LEGITIMATE_LEXICAL_S0", "ALREADY_3_GEAR"}:
                    keep = False
                elif "is_determinism_collapse" in s1_res and not bool(s1_res["is_determinism_collapse"]):
                    keep = False
                else:
                    if s1_res.get("severity_score") is not None:
                        severity = _severity_from_score(s1_res["severity_score"], fallback=severity)
                    confidence = float(s1_res.get("confidence", confidence) or confidence)
            except Exception as exc:
                fallback_reasons.append(f"s1_fallback:{type(exc).__name__}:{exc}")

        if keep and active_s2 is not None:
            try:
                s2_res = active_s2(cand)
                s2_invoked = True
                cand_s2_used = True
                raw_model = s2_res.get("openrouter_model") or s2_res.get("model")
                if raw_model:
                    cand_openrouter_model = str(raw_model)
                    if cand_openrouter_model not in openrouter_models:
                        openrouter_models.append(cand_openrouter_model)
                if "cache_hit" in s2_res and s2_res["cache_hit"] is not None:
                    cand_cache_hit = bool(s2_res["cache_hit"])
                    if cand_cache_hit:
                        openrouter_cache_hits += 1
                if s2_res.get("s2_context_chars") is not None:
                    s2_context_chars_total += int(s2_res["s2_context_chars"] or 0)
                if isinstance(s2_res.get("s2_context_files"), Sequence) and not isinstance(
                    s2_res.get("s2_context_files"), (str, bytes)
                ):
                    s2_context_files_seen.update(str(p) for p in s2_res["s2_context_files"])
                if isinstance(s2_res.get("s2_tool_calls"), Sequence) and not isinstance(
                    s2_res.get("s2_tool_calls"), (str, bytes)
                ):
                    s2_tool_calls_count += len(s2_res["s2_tool_calls"])
                if s2_res.get("s2_exploration_turns") is not None:
                    s2_exploration_turns_total += int(s2_res["s2_exploration_turns"] or 0)
                if "is_determinism_collapse" in s2_res and not bool(s2_res["is_determinism_collapse"]):
                    keep = False
                else:
                    severity = _normalize_severity(s2_res.get("severity"), fallback=severity)
                    if s2_res.get("explanation"):
                        explanation = str(s2_res["explanation"])
                    for key in ("s0_keep", "s1_jev_gate", "s2_openrouter_synth", "portal_dag_sketch"):
                        if s2_res.get(key):
                            migration_plan[key] = str(s2_res[key])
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

        raw_spans = cand.get("line_spans") or []
        spans_tuple = tuple((int(pair[0]), int(pair[1])) for pair in raw_spans if len(pair) == 2)

        findings.append(
            DeterminismCollapseFindingV1(
                kind=DETERMINISM_COLLAPSE_KIND,
                severity=severity,
                path=str(cand["path"]),
                line_spans=spans_tuple,
                regex_count=int(cand.get("regex_count") or 0),
                lexical_s0_count=int(cand.get("lexical_s0_count") or 0),
                semantic_signal_count=sem_count,
                semantic_categories=sem_cats,
                has_s1_jev=bool(cand.get("has_s1_jev")),
                has_s2_openrouter=bool(cand.get("has_s2_openrouter")),
                has_smartscript_v2=bool(cand.get("has_smartscript_v2")),
                explanation=explanation,
                migration_plan=migration_plan,
                engine=cand_engine,
                confidence=confidence,
                jev_call_id=cand_jev_call_id,
                openrouter_model=cand_openrouter_model,
                cache_hit=cand_cache_hit,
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

    counts_by_severity = {sev: 0 for sev in SEVERITIES}
    for f in findings:
        counts_by_severity[f.severity] = counts_by_severity.get(f.severity, 0) + 1

    return DeterminismCollapseReportV1(
        schema_version=SCHEMA_VERSION,
        generated_at=_utc_now_iso(),
        repo_root=str(root),
        engine=report_engine,
        files_scanned=len(py_files),
        candidates_evaluated=len(candidates),
        findings=tuple(findings),
        counts_by_severity=counts_by_severity,
        receipts={
            "mode": norm_mode,
            "jev_s1_invoked": s1_invoked,
            "s2_openrouter_invoked": s2_invoked,
            "jev_call_ids": jev_call_ids,
            "openrouter_models": openrouter_models,
            "openrouter_cache_hits": openrouter_cache_hits,
            "s2_context_chars": s2_context_chars_total,
            "s2_context_files_count": len(s2_context_files_seen),
            "s2_tool_calls_count": s2_tool_calls_count,
            "s2_exploration_turns": s2_exploration_turns_total,
            "fallback_reasons": list(dict.fromkeys(fallback_reasons)),
            "s0_elapsed_ms": s0_elapsed_ms,
        },
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="3-Gear Determinism-Collapse Detector Auditor Cell."
    )
    parser.add_argument("--repo-root", default=".", help="Repository root to scan.")
    parser.add_argument(
        "--scan",
        action="append",
        dest="scan_paths",
        default=None,
        help="Relative file or directory to scan (repeatable).",
    )
    parser.add_argument(
        "--mode",
        choices=("auto", "offline", "live"),
        default="auto",
        help="Audit execution mode (default: auto).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit full report as JSON.",
    )
    parser.add_argument(
        "--max-candidates",
        type=int,
        default=None,
        help="Optional cap on evaluated S0 candidates (default: unlimited).",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    report = audit_determinism_collapse(
        repo_root=args.repo_root,
        scan_paths=args.scan_paths,
        mode=args.mode,
        max_candidates=args.max_candidates,
    )
    if args.as_json:
        print(report.to_json())
    else:
        print(
            f"[{report.schema_version}] engine={report.engine} "
            f"files_scanned={report.files_scanned} "
            f"candidates={report.candidates_evaluated} "
            f"findings={len(report.findings)}"
        )
        for f in report.findings:
            print(
                f"  - [{f.severity}] {f.path} regex={f.regex_count} "
                f"semantic_cats={','.join(f.semantic_categories)}"
            )
    return 0


__all__ = [
    "CHOICE_LABELS",
    "DETERMINISM_COLLAPSE_KIND",
    "DeterminismCollapseFindingV1",
    "DeterminismCollapseReportV1",
    "OPENROUTER_FLOOR_MODEL",
    "SCHEMA_VERSION",
    "SEVERITIES",
    "_collect_architectural_context",
    "_run_readonly_s2_tool",
    "audit_determinism_collapse",
    "main",
    "scan_python_determinism_facts",
]


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
