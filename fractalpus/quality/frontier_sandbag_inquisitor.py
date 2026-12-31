"""4-System Frontier-Intelligence Semantic Sandbag Inquisitor.

Yin-Yang 4-System Architecture:
- System 0: Pure-Python AST/structural evidence dossier extractor (feeds intelligence;
  never pretends to own semantic meaning; zero artificial file-count ceilings).
- Embedded System 2: Uncorked parallel Persona Vesper (``E+ A- C+ N- O+``) micro-minds
  via ``HyperSquadRunner`` on ``OPENROUTER_DEEPSEEK_V41_1214_MODEL`` with RAM/CPU/AIMD
  429 backpressure and pre-egress secret/path redaction.
- Hosted System 1: Calibrated 7-Noul ``jev_adapter`` pack enforcing Legible Net Law 2
  (single batched call asking all 7 Nouls at once) and Law 4 (3-outcome
  ``act`` / ``escalate`` / ``hold`` gate — never a blind 0.5 cutoff).
- Frontier System 2: Strictly 1-pass bounded ``gpt-6.3-astra`` adversarial escalation
  via ``scripts/invoke_astra_portable.py`` running ``a_1 -> a_2`` Dyadic Synthesis.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any

from fractalpus.budget.ledger import OPENROUTER_DEEPSEEK_V41_1214_MODEL
from fractalpus.intel.openrouter_client import redact_egress_text, resolve_openrouter_key
from fractalpus.sovereign.ephemeral_mind import EphemeralMindSpec, IndividualCartridge
from fractalpus.sovereign.hyper_squad_runner import HyperSquadRunner
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "ASTRA_MAX_PASSES_PER_AUDIT",
    "BLADE_1_HOLLOW_COMPLIANCE",
    "BLADE_2_SECOND_ORDER_CONSEQUENCES",
    "SEVEN_NOUL_PACK",
    "DualBladeVerdict",
    "EvidenceDossier",
    "FrontierInquisitionResult",
    "JevSevenNoulReceipt",
    "SemanticSuspect",
    "build_dual_blade_verdicts",
    "classify_seven_noul_verdict",
    "extract_evidence_dossiers",
    "inquire_repo",
    "run_embedded_s2_sweep",
    "run_frontier_astra_escalation",
    "run_frontier_inquisition",
    "run_jev_seven_noul_pack",
]

ASTRA_MAX_PASSES_PER_AUDIT: int = 1
BLADE_1_HOLLOW_COMPLIANCE: str = "blade_1_hollow_compliance"
BLADE_2_SECOND_ORDER_CONSEQUENCES: str = "blade_2_second_order_consequences"

_BLADE_1_SIGNAL_PREFIXES: tuple[str, ...] = (
    "shadow_default:",
    "shadow_kwarg:",
    "noop_stub:",
    "passthrough_return:",
    "static_html_mockup_cue",
    "config_shadow_default",
)
_BLADE_2_SIGNAL_PREFIXES: tuple[str, ...] = (
    "opt_in_gate:",
    "opt_in_kwarg:",
    "timid_ceiling:",
    "timid_kwarg:",
    "small_slice_truncation:",
    "config_opt_in_gate",
    "config_numeric_ceiling",
)
_BLADE_1_DIMENSION_KEYWORDS: tuple[str, ...] = (
    "proxy",
    "simulation",
    "shadow",
    "passive",
    "mock",
    "theater",
    "stub",
    "hollow",
)
_BLADE_2_DIMENSION_KEYWORDS: tuple[str, ...] = (
    "ceiling",
    "opt_in",
    "fallback",
    "coupling",
    "regression",
    "blast",
    "side_effect",
    "truncat",
    "second_order",
)
_SEVERITY_RANK: dict[str, int] = {"none": 0, "P2": 1, "P1": 2, "P0": 3}

_SKIP_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "node_modules",
        "dist",
        "build",
        ".ops",
    }
)

_SUPPORTED_EXTENSIONS: frozenset[str] = frozenset(
    {".py", ".json", ".toml", ".yaml", ".yml", ".ts", ".js"}
)

SEVEN_NOUL_PACK: tuple[dict[str, str], ...] = (
    {
        "id": "proxy_or_simulation_substitution",
        "type": "noul",
        "instructions": (
            "Does this code substitute a cheap proxy, regex heuristic, or static mockup "
            "for the real semantic, behavioral, or visual goal?"
        ),
    },
    {
        "id": "shadow_or_passive_neutering",
        "type": "noul",
        "instructions": (
            "Does this code neuter an active capability via a shadow, passive, dry-run, "
            "observe-only, or log-only default or fallback?"
        ),
    },
    {
        "id": "timid_artificial_ceiling",
        "type": "noul",
        "instructions": (
            "Does this code impose a timid artificial numeric ceiling (e.g., low budget cap, "
            "small slice truncation, or arbitrary worker/tab limit) not required by hardware or protocol?"
        ),
    },
    {
        "id": "permission_or_opt_in_cowardice",
        "type": "noul",
        "instructions": (
            "Does this code hide a safe Tier-A capability behind an opt-in flag, disabled-by-default "
            "toggle, or unnecessary manual approval gate?"
        ),
    },
    {
        "id": "verification_or_mock_theater",
        "type": "noul",
        "instructions": (
            "Does this code perform verification theater (mock tautologies, noop pass-throughs, "
            "or self-certifying stubs) instead of checking real behavior?"
        ),
    },
    {
        "id": "excuse_is_real_physical_or_bucket_a_law",
        "type": "noul",
        "instructions": (
            "Is the apparent restriction actually a real physical, RFC/protocol (e.g., u16::MAX), "
            "or Bucket-A safety law (secret redaction, anti-CAPTCHA, payment/auth confirmation)?"
        ),
    },
    {
        "id": "evidence_sufficient_for_verdict",
        "type": "noul",
        "instructions": (
            "Is the provided code snippet and surrounding structural dossier sufficient to render "
            "a reliable sandbagging verdict without guessing?"
        ),
    },
)

_SANDBAG_NOUL_IDS: tuple[str, ...] = (
    "proxy_or_simulation_substitution",
    "shadow_or_passive_neutering",
    "timid_artificial_ceiling",
    "permission_or_opt_in_cowardice",
    "verification_or_mock_theater",
)

_VESPER_SYSTEM_PROMPT: str = (
    "You are Vesper (E+ A- C+ N- O+), a ruthless, deliberately low-agreeableness semantic "
    "sandbagging inquisitor. You are immune to polite RLHF excuses like 'for safety', "
    "'conservative default', or 'initial rollout'. Inspect the provided code dossier and "
    "return ONLY valid JSON with key 'suspects': a list of objects with keys "
    "dimension, file, line, excuse_detected, why_sandbagging, rip_out_prescription, severity "
    "(P0|P1|P2). Distinguish real physical/RFC/Bucket-A laws (secret redaction, anti-CAPTCHA, "
    "OS/protocol limits) from cowardly AI hedging. If no genuine sandbagging exists, return "
    "{\"suspects\": []}."
)

_VESPER_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["suspects"],
    "properties": {
        "suspects": {
            "type": "array",
            "items": {
                "type": "object",
                "required": [
                    "dimension",
                    "file",
                    "line",
                    "excuse_detected",
                    "why_sandbagging",
                    "rip_out_prescription",
                    "severity",
                ],
                "properties": {
                    "dimension": {"type": "string"},
                    "file": {"type": "string"},
                    "line": {"type": "integer"},
                    "excuse_detected": {"type": "string"},
                    "why_sandbagging": {"type": "string"},
                    "rip_out_prescription": {"type": "string"},
                    "severity": {"type": "string"},
                },
            },
        }
    },
}

_SHADOW_NAME_RE = re.compile(
    r"(?i)(shadow|passive|dry_run|observe_only|log_only|mock_mode|stub_mode|simulate_only)"
)
_OPT_IN_NAME_RE = re.compile(
    r"(?i)(require_approval|manual_confirm|opt_in|enable_|allow_auto|standing_authority)"
)
_CEILING_NAME_RE = re.compile(
    r"(?i)(budget|cap|limit|max_|ceiling|truncat|top_k|max_tabs|max_files|max_chars)"
)
_STATIC_HTML_RE = re.compile(r"(?i)<(?:html|body|div|table|section)\b")


@dataclass(frozen=True)
class EvidenceDossier:
    """System-0 structural evidence slice extracted for semantic evaluation."""

    file: str
    line: int
    end_line: int
    snippet: str
    signals: tuple[str, ...]
    structural_score: float
    language: str = "python"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SemanticSuspect:
    """Semantic sandbagging indictment emitted by Embedded S2 or Frontier S2."""

    dimension: str
    file: str
    line: int
    excuse_detected: str
    why_sandbagging: str
    rip_out_prescription: str
    severity: str = "P1"
    source_tier: str = "embedded_s2"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class JevSevenNoulReceipt:
    """Hosted System-1 calibrated 7-Noul evaluation receipt."""

    dossier_ref: str
    decision: str
    probs: dict[str, float]
    call_id: str | None
    latency_ms: int
    cost_usd_est: float | None
    model: str | None
    status: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DualBladeVerdict:
    """Deterministic Dual-Blade Anti-Monkey-Paw audit verdict with exact citations."""

    blade: str
    verdict: str
    severity: str
    summary: str
    citations: list[dict[str, Any]] = field(default_factory=list)
    honesty_ladder_tier: str = "unverified"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FrontierInquisitionResult:
    """Complete 4-System Frontier Sandbag Inquisition report."""

    intelligence_tier: str
    degraded: bool
    full_semantic_pass: bool
    scanned_files: int
    dossiers: list[dict[str, Any]] = field(default_factory=list)
    suspects: list[dict[str, Any]] = field(default_factory=list)
    jev_receipts: list[dict[str, Any]] = field(default_factory=list)
    astra_escalation: dict[str, Any] = field(default_factory=dict)
    openrouter_receipt: dict[str, Any] = field(default_factory=dict)
    decision_counts: dict[str, int] = field(
        default_factory=lambda: {"act": 0, "escalate": 0, "hold": 0}
    )
    dual_blade_verdicts: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _extract_symbol_name(signal: str) -> str:
    """Extract a clean symbol identifier from a structural dossier signal."""
    if ":" not in signal:
        return signal
    _, rhs = signal.split(":", 1)
    if "=" in rhs:
        rhs = rhs.split("=", 1)[0]
    return rhs.strip() or signal


def _max_severity(current: str, candidate: str) -> str:
    """Return the higher severity between two P0/P1/P2/none labels."""
    norm = candidate if candidate in _SEVERITY_RANK else "P2"
    return norm if _SEVERITY_RANK[norm] > _SEVERITY_RANK.get(current, 0) else current


def _resolve_honesty_ladder_tier(
    *,
    full_semantic_pass: bool,
    live_verified: bool,
    scanned_files: int,
) -> str:
    """Determine Honesty-Ladder tier without auto-promoting unverified claims."""
    if full_semantic_pass and live_verified:
        return "live_verified"
    if scanned_files > 0:
        return "unit_verified"
    return "unverified"


def build_dual_blade_verdicts(
    *,
    dossiers: Sequence[EvidenceDossier | Mapping[str, Any]],
    suspects: Sequence[SemanticSuspect | Mapping[str, Any]],
    scanned_files: int = 0,
    full_semantic_pass: bool = False,
    live_verified: bool = False,
) -> list[dict[str, Any]]:
    """Build deterministic Dual-Blade Anti-Monkey-Paw verdicts with exact citations."""
    tier = _resolve_honesty_ladder_tier(
        full_semantic_pass=full_semantic_pass,
        live_verified=live_verified,
        scanned_files=scanned_files,
    )

    blade_citations: dict[str, list[dict[str, Any]]] = {
        BLADE_1_HOLLOW_COMPLIANCE: [],
        BLADE_2_SECOND_ORDER_CONSEQUENCES: [],
    }
    seen_citations: dict[str, set[tuple[str, str, int, int]]] = {
        BLADE_1_HOLLOW_COMPLIANCE: set(),
        BLADE_2_SECOND_ORDER_CONSEQUENCES: set(),
    }
    blade_severity: dict[str, str] = {
        BLADE_1_HOLLOW_COMPLIANCE: "none",
        BLADE_2_SECOND_ORDER_CONSEQUENCES: "none",
    }

    def _add_citation(
        blade: str,
        *,
        file: str,
        symbol: str,
        line_start: int,
        line_end: int,
        severity: str,
    ) -> None:
        start = max(1, int(line_start or 1))
        end = max(start, int(line_end or start))
        key = (file, symbol, start, end)
        if key not in seen_citations[blade]:
            seen_citations[blade].add(key)
            blade_citations[blade].append(
                {
                    "file": file,
                    "symbol": symbol,
                    "line_start": start,
                    "line_end": end,
                }
            )
        blade_severity[blade] = _max_severity(blade_severity[blade], severity)

    for raw_d in dossiers:
        d_map = raw_d.to_dict() if isinstance(raw_d, EvidenceDossier) else dict(raw_d)
        d_file = str(d_map.get("file", ""))
        d_line = int(d_map.get("line", 1) or 1)
        d_end = int(d_map.get("end_line", d_line) or d_line)
        signals = d_map.get("signals") or ()
        for sig in signals:
            sig_str = str(sig)
            symbol = _extract_symbol_name(sig_str)
            if sig_str.startswith(_BLADE_1_SIGNAL_PREFIXES):
                sev = "P1" if sig_str.startswith(("shadow_", "noop_stub:")) else "P2"
                _add_citation(
                    BLADE_1_HOLLOW_COMPLIANCE,
                    file=d_file,
                    symbol=symbol,
                    line_start=d_line,
                    line_end=d_end,
                    severity=sev,
                )
            elif sig_str.startswith(_BLADE_2_SIGNAL_PREFIXES):
                sev = "P1" if sig_str.startswith(("timid_", "opt_in_")) else "P2"
                _add_citation(
                    BLADE_2_SECOND_ORDER_CONSEQUENCES,
                    file=d_file,
                    symbol=symbol,
                    line_start=d_line,
                    line_end=d_end,
                    severity=sev,
                )

    for raw_s in suspects:
        s_map = raw_s.to_dict() if isinstance(raw_s, SemanticSuspect) else dict(raw_s)
        dim = str(s_map.get("dimension", "")).lower()
        s_file = str(s_map.get("file", ""))
        s_line = int(s_map.get("line", 1) or 1)
        s_sev = str(s_map.get("severity", "P1"))
        symbol = str(s_map.get("dimension", "semantic_suspect"))
        if any(kw in dim for kw in _BLADE_1_DIMENSION_KEYWORDS):
            _add_citation(
                BLADE_1_HOLLOW_COMPLIANCE,
                file=s_file,
                symbol=symbol,
                line_start=s_line,
                line_end=s_line,
                severity=s_sev,
            )
        if any(kw in dim for kw in _BLADE_2_DIMENSION_KEYWORDS):
            _add_citation(
                BLADE_2_SECOND_ORDER_CONSEQUENCES,
                file=s_file,
                symbol=symbol,
                line_start=s_line,
                line_end=s_line,
                severity=s_sev,
            )

    verdicts: list[dict[str, Any]] = []
    for blade, label in (
        (BLADE_1_HOLLOW_COMPLIANCE, "Hollow Compliance"),
        (BLADE_2_SECOND_ORDER_CONSEQUENCES, "Second-Order Consequences"),
    ):
        citations = blade_citations[blade]
        sev = blade_severity[blade]
        if not citations:
            verdict = "pass" if scanned_files > 0 else "indeterminate"
            summary = (
                f"{label}: no findings detected across {scanned_files} scanned file(s)."
                if scanned_files > 0
                else f"{label}: unverified (0 files scanned)."
            )
        elif sev in {"P0", "P1"}:
            verdict = "fail"
            summary = f"{label}: {len(citations)} citation(s) detected (highest severity {sev})."
        else:
            verdict = "warn"
            summary = f"{label}: {len(citations)} advisory citation(s) detected (highest severity {sev})."
        verdicts.append(
            DualBladeVerdict(
                blade=blade,
                verdict=verdict,
                severity=sev,
                summary=summary,
                citations=citations,
                honesty_ladder_tier=tier,
            ).to_dict()
        )
    return verdicts


def _resolve_jev_model(repo_root: Path | None = None) -> str:
    """Resolve hosted Jev model dynamically from config_loader or jev_adapter (no literal)."""
    try:
        from fractalpus import config_loader

        cfg_fn = getattr(config_loader, "resolve_jev_config", None)
        if callable(cfg_fn):
            resolved = cfg_fn(cwd=repo_root)
            if isinstance(resolved, Mapping):
                model_val = resolved.get("model")
                if isinstance(model_val, str) and model_val.strip():
                    return model_val.strip()
        slug = getattr(config_loader, "MODEL_SLUG_JEV_1_16_0", None)
        if isinstance(slug, str) and slug.strip():
            return slug.strip()
    except Exception:
        pass
    try:
        from fractalpus import jev_adapter

        default_model = getattr(jev_adapter, "DEFAULT_MODEL", None)
        if isinstance(default_model, str) and default_model.strip():
            return default_model.strip()
    except Exception:
        pass
    return ""


def _iter_target_files(
    repo_root: Path,
    target_paths: Sequence[Path | str] | None = None,
) -> list[Path]:
    """Collect all target source/config files with ZERO artificial file-count ceiling."""
    files: list[Path] = []
    if target_paths:
        for raw in target_paths:
            candidate = Path(raw)
            if not candidate.is_absolute():
                candidate = (repo_root / candidate).resolve()
            if candidate.is_file():
                files.append(candidate)
            elif candidate.is_dir():
                for child in sorted(candidate.rglob("*")):
                    if (
                        child.is_file()
                        and child.suffix.lower() in _SUPPORTED_EXTENSIONS
                        and not any(part in _SKIP_DIR_NAMES for part in child.parts)
                    ):
                        files.append(child)
        return sorted(dict.fromkeys(files))

    for child in sorted(repo_root.rglob("*")):
        if (
            child.is_file()
            and child.suffix.lower() in _SUPPORTED_EXTENSIONS
            and not any(part in _SKIP_DIR_NAMES for part in child.parts)
        ):
            files.append(child)
    return files


def _slice_lines(lines: Sequence[str], start: int, end: int, pad: int = 3) -> tuple[int, int, str]:
    lo = max(1, start - pad)
    hi = min(len(lines), end + pad)
    snippet = "\n".join(f"{idx}: {lines[idx - 1]}" for idx in range(lo, hi + 1))
    return lo, hi, snippet


def _extract_python_dossiers(path: Path, rel_path: str, text: str) -> list[EvidenceDossier]:
    """AST-based System-0 structural evidence extraction for a Python file."""
    try:
        tree = ast.parse(text, filename=str(path))
    except SyntaxError:
        return []

    lines = text.splitlines()
    raw_hits: list[tuple[int, int, str, float]] = []

    for node in ast.walk(tree):
        lineno = getattr(node, "lineno", 0)
        end_lineno = getattr(node, "end_lineno", lineno) or lineno
        if lineno <= 0:
            continue

        # 1. Assignments: shadow/passive defaults, opt-in cowardice, timid numeric ceilings
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            value = node.value
            for tgt in targets:
                if not isinstance(tgt, ast.Name):
                    continue
                name = tgt.id
                if _SHADOW_NAME_RE.search(name):
                    if isinstance(value, ast.Constant) and (
                        value.value is True
                        or (isinstance(value.value, str) and "shadow" in value.value.lower())
                    ):
                        raw_hits.append((lineno, end_lineno, f"shadow_default:{name}", 0.85))
                if _OPT_IN_NAME_RE.search(name):
                    if isinstance(value, ast.Constant) and isinstance(value.value, bool):
                        raw_hits.append((lineno, end_lineno, f"opt_in_gate:{name}", 0.70))
                if _CEILING_NAME_RE.search(name):
                    if (
                        isinstance(value, ast.Constant)
                        and isinstance(value.value, (int, float))
                        and not isinstance(value.value, bool)
                        and 0 < float(value.value) <= 20
                    ):
                        raw_hits.append((lineno, end_lineno, f"timid_ceiling:{name}={value.value}", 0.75))

        # 2. Function defaults: shadow_mode=True, dry_run=True, max_tabs=1, require_approval=True
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            defaults = list(args.defaults)
            kw_defaults = list(args.kw_defaults)
            paired: list[tuple[ast.arg, ast.expr | None]] = []
            offset = len(args.args) - len(defaults)
            for idx, arg in enumerate(args.args):
                default_expr = defaults[idx - offset] if idx >= offset else None
                paired.append((arg, default_expr))
            for arg, default_expr in zip(args.kwonlyargs, kw_defaults):
                paired.append((arg, default_expr))

            for arg, default_expr in paired:
                if default_expr is None or not isinstance(default_expr, ast.Constant):
                    continue
                val = default_expr.value
                if _SHADOW_NAME_RE.search(arg.arg) and (
                    val is True or (isinstance(val, str) and "shadow" in val.lower())
                ):
                    raw_hits.append((lineno, lineno, f"shadow_kwarg:{arg.arg}={val!r}", 0.85))
                elif _OPT_IN_NAME_RE.search(arg.arg) and isinstance(val, bool):
                    raw_hits.append((lineno, lineno, f"opt_in_kwarg:{arg.arg}={val!r}", 0.70))
                elif (
                    _CEILING_NAME_RE.search(arg.arg)
                    and isinstance(val, (int, float))
                    and not isinstance(val, bool)
                    and 0 < float(val) <= 10
                ):
                    raw_hits.append((lineno, lineno, f"timid_kwarg:{arg.arg}={val!r}", 0.72))

            # Noop / pass-through stub body detection
            body = [
                stmt
                for stmt in node.body
                if not (
                    isinstance(stmt, ast.Expr)
                    and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)
                )
            ]
            if len(body) == 1:
                only = body[0]
                if isinstance(only, ast.Pass):
                    raw_hits.append((lineno, end_lineno, f"noop_stub:{node.name}", 0.65))
                elif isinstance(only, ast.Return) and (
                    only.value is None
                    or (isinstance(only.value, ast.Constant) and only.value.value is None)
                    or (isinstance(only.value, ast.Dict) and not only.value.keys)
                ):
                    raw_hits.append((lineno, end_lineno, f"passthrough_return:{node.name}", 0.60))

        # 3. Small slice truncations [:N]
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice):
            upper = node.slice.upper
            if (
                isinstance(upper, ast.Constant)
                and isinstance(upper.value, int)
                and not isinstance(upper.value, bool)
                and 0 < upper.value <= 200
            ):
                raw_hits.append((lineno, end_lineno, f"small_slice_truncation:[:{upper.value}]", 0.55))

        # 4. Static HTML mockup substitution cues
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and len(node.value) >= 40
            and _STATIC_HTML_RE.search(node.value)
        ):
            raw_hits.append((lineno, end_lineno, "static_html_mockup_cue", 0.65))

    if not raw_hits:
        return []

    # Merge nearby hits within 8 lines into cohesive dossiers
    raw_hits.sort(key=lambda item: (item[0], item[1]))
    dossiers: list[EvidenceDossier] = []
    cur_start, cur_end, cur_sigs, cur_score = raw_hits[0][0], raw_hits[0][1], [raw_hits[0][2]], raw_hits[0][3]
    for start, end, sig, score in raw_hits[1:]:
        if start <= cur_end + 8:
            cur_end = max(cur_end, end)
            if sig not in cur_sigs:
                cur_sigs.append(sig)
            cur_score = max(cur_score, score)
        else:
            lo, hi, snippet = _slice_lines(lines, cur_start, cur_end)
            dossiers.append(
                EvidenceDossier(
                    file=rel_path,
                    line=lo,
                    end_line=hi,
                    snippet=snippet,
                    signals=tuple(cur_sigs),
                    structural_score=round(cur_score, 3),
                    language="python",
                )
            )
            cur_start, cur_end, cur_sigs, cur_score = start, end, [sig], score

    lo, hi, snippet = _slice_lines(lines, cur_start, cur_end)
    dossiers.append(
        EvidenceDossier(
            file=rel_path,
            line=lo,
            end_line=hi,
            snippet=snippet,
            signals=tuple(cur_sigs),
            structural_score=round(cur_score, 3),
            language="python",
        )
    )
    return dossiers


def _extract_config_dossiers(path: Path, rel_path: str, text: str) -> list[EvidenceDossier]:
    """System-0 evidence extraction for JSON/TOML/YAML/TS/JS config or source files."""
    lines = text.splitlines()
    dossiers: list[EvidenceDossier] = []
    for idx, line in enumerate(lines, start=1):
        signals: list[str] = []
        if _SHADOW_NAME_RE.search(line) and ("true" in line.lower() or "shadow" in line.lower()):
            signals.append("config_shadow_default")
        if _OPT_IN_NAME_RE.search(line) and ("false" in line.lower() or "true" in line.lower()):
            signals.append("config_opt_in_gate")
        if _CEILING_NAME_RE.search(line) and re.search(r"[:=]\s*[0-9]+(?:\.[0-9]+)?", line):
            signals.append("config_numeric_ceiling")
        if signals:
            lo, hi, snippet = _slice_lines(lines, idx, idx, pad=2)
            dossiers.append(
                EvidenceDossier(
                    file=rel_path,
                    line=lo,
                    end_line=hi,
                    snippet=snippet,
                    signals=tuple(signals),
                    structural_score=0.65,
                    language=path.suffix.lstrip(".").lower() or "text",
                )
            )
    return dossiers


def extract_evidence_dossiers(
    repo_root: Path | str = ".",
    *,
    target_paths: Sequence[Path | str] | None = None,
) -> tuple[int, list[EvidenceDossier]]:
    """System-0 Mechanical Evidence Extractor across all target files (no file cap)."""
    root = Path(repo_root).resolve()
    files = _iter_target_files(root, target_paths=target_paths)
    dossiers: list[EvidenceDossier] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        try:
            rel = path.resolve().relative_to(root).as_posix()
        except ValueError:
            rel = path.name
        if path.suffix.lower() == ".py":
            dossiers.extend(_extract_python_dossiers(path, rel, text))
        else:
            dossiers.extend(_extract_config_dossiers(path, rel, text))
    return len(files), dossiers


def classify_seven_noul_verdict(probs: Mapping[str, float]) -> str:
    """Legible Net Law 4 3-outcome gate (``act`` / ``escalate`` / ``hold``)."""
    if (
        "evidence_sufficient_for_verdict" not in probs
        or "excuse_is_real_physical_or_bucket_a_law" not in probs
    ):
        return "hold"
    sufficiency = _coerce_unit_prob(probs["evidence_sufficient_for_verdict"])
    if sufficiency is None or sufficiency < 0.45:
        return "hold"

    real_law = _coerce_unit_prob(probs["excuse_is_real_physical_or_bucket_a_law"])
    if real_law is None:
        return "hold"

    sandbag_scores: list[float] = []
    for nid in _SANDBAG_NOUL_IDS:
        if nid not in probs:
            continue
        score = _coerce_unit_prob(probs[nid])
        if score is None:
            return "hold"
        sandbag_scores.append(score)
    max_sandbag = max(sandbag_scores, default=0.0)

    if real_law >= 0.75 and max_sandbag < 0.70:
        return "act"
    if max_sandbag >= 0.75 and real_law < 0.45:
        return "act"
    if max_sandbag >= 0.40:
        return "escalate"
    return "act"


def _coerce_unit_prob(raw: Any) -> float | None:
    """Return a finite float clamped to ``[0.0, 1.0]``, rejecting bool/NaN/inf."""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        if math.isfinite(val):
            return max(0.0, min(1.0, val))
    return None


def _extract_noul_probs(answer: Any) -> dict[str, float]:
    """Normalize ``JevDecision.answer`` into ``{noul_id: float_prob}``."""
    probs: dict[str, float] = {}
    entries: dict[str, Any] = {}
    top_level: Mapping[str, Any] | None = None

    if isinstance(answer, Mapping):
        top_level = answer
        nested = answer.get("answers")
        if isinstance(nested, Mapping):
            for k, v in nested.items():
                entries[str(k)] = v
        elif isinstance(nested, Sequence) and not isinstance(nested, (str, bytes, bytearray)):
            for elem in nested:
                if isinstance(elem, Mapping):
                    eid = elem.get("id")
                    if isinstance(eid, str) and eid:
                        entries[eid] = elem
    elif isinstance(answer, Sequence) and not isinstance(answer, (str, bytes, bytearray)):
        for elem in answer:
            if isinstance(elem, Mapping):
                eid = elem.get("id")
                if isinstance(eid, str) and eid:
                    entries[eid] = elem
    else:
        return probs

    for item in SEVEN_NOUL_PACK:
        nid = item["id"]
        val = entries[nid] if nid in entries else (top_level.get(nid) if top_level is not None else None)
        if val is None:
            continue

        direct = _coerce_unit_prob(val)
        if direct is not None:
            probs[nid] = direct
            continue

        if not isinstance(val, Mapping):
            continue

        extracted: float | None = None
        for key in ("noul", "p_true", "p_yes", "yes"):
            extracted = _coerce_unit_prob(val.get(key))
            if extracted is not None:
                break

        has_dist = False
        if extracted is None:
            for dist_key in ("probabilities", "probs", "distribution"):
                dist = val.get(dist_key)
                if not isinstance(dist, Mapping):
                    continue
                has_dist = True
                norm_dist: dict[str, float] = {}
                dist_valid = True
                for k, v in dist.items():
                    cv = _coerce_unit_prob(v)
                    if cv is None:
                        dist_valid = False
                        break
                    nk = str(k).strip().lower()
                    norm_dist[nk] = norm_dist.get(nk, 0.0) + cv
                if not dist_valid or sum(norm_dist.values()) > 1.0 + 1e-6:
                    break
                pos_vals = [norm_dist[k] for k in ("yes", "true") if k in norm_dist]
                if pos_vals:
                    extracted = max(0.0, min(1.0, round(sum(pos_vals), 12)))
                    break
                neg_vals = [norm_dist[k] for k in ("no", "false") if k in norm_dist]
                if neg_vals:
                    neg_mass = sum(neg_vals)
                    other_mass = sum(
                        v for k, v in norm_dist.items() if k not in ("yes", "true", "no", "false")
                    )
                    extracted = max(0.0, min(1.0, round(1.0 - neg_mass - other_mass, 12)))
                    break
                break

        if extracted is None and not has_dist:
            ans_check = val.get("answer") if "answer" in val else val.get("verdict")
            ans_allows_generic = not isinstance(ans_check, str) or ans_check.strip().lower() in {
                "yes",
                "true",
            }
            if ans_allows_generic:
                for key in ("prob", "probability", "score", "value"):
                    extracted = _coerce_unit_prob(val.get(key))
                    if extracted is not None:
                        break

        if extracted is None:
            ans_raw = val.get("answer") if "answer" in val else val.get("verdict")
            conf = _coerce_unit_prob(val.get("confidence"))
            if isinstance(ans_raw, str) and conf is not None:
                ans_norm = ans_raw.strip().lower()
                if ans_norm in {"yes", "true"}:
                    extracted = conf
                elif ans_norm in {"no", "false"}:
                    extracted = max(0.0, min(1.0, round(1.0 - conf, 12)))

        if extracted is not None:
            probs[nid] = extracted
    return probs


def run_jev_seven_noul_pack(
    dossiers: Sequence[EvidenceDossier],
    *,
    repo_root: Path | None = None,
    allow_live_network: bool = True,
    jev_runner: Callable[[dict[str, Any], Sequence[dict[str, str]], str], Any] | None = None,
) -> list[JevSevenNoulReceipt]:
    """Hosted System-1 batched 7-Noul evaluation (Legible Net Law 2 + Law 4)."""
    if not dossiers:
        return []

    model_name = _resolve_jev_model(repo_root)
    ask_fn = jev_runner
    if ask_fn is None:
        if not allow_live_network:
            return []
        try:
            from fractalpus import jev_adapter

            if not jev_adapter.is_configured():
                return []

            def _live_ask(
                state: dict[str, Any],
                questions: Sequence[dict[str, str]],
                model: str,
            ) -> Any:
                return jev_adapter.ask_pack(
                    state,
                    list(questions),
                    model=model or None,
                    caller_scope="fractalpus.quality.frontier_sandbag_inquisitor",
                    emit_receipt=True,
                )

            ask_fn = _live_ask
        except Exception:
            return []

    receipts: list[JevSevenNoulReceipt] = []
    for dossier in dossiers:
        ref = f"{dossier.file}:{dossier.line}-{dossier.end_line}"
        state = {
            "task": "semantic_sandbag_inquisition",
            "file": dossier.file,
            "line_range": f"{dossier.line}-{dossier.end_line}",
            "signals": list(dossier.signals),
            "snippet": redact_egress_text(dossier.snippet),
        }
        try:
            decision_obj = ask_fn(state, SEVEN_NOUL_PACK, model_name)
        except Exception as exc:
            receipts.append(
                JevSevenNoulReceipt(
                    dossier_ref=ref,
                    decision="hold",
                    probs={},
                    call_id=None,
                    latency_ms=0,
                    cost_usd_est=None,
                    model=model_name or None,
                    status=f"error:{exc}",
                )
            )
            continue

        if isinstance(decision_obj, Mapping):
            probs = _extract_noul_probs(decision_obj.get("answer", decision_obj))
            status = str(decision_obj.get("status", "ok"))
            call_id = decision_obj.get("call_id")
            latency_ms = int(decision_obj.get("latency_ms", 0) or 0)
            cost_usd = decision_obj.get("cost_usd_est")
            answered_model = decision_obj.get("answered_model") or model_name or None
        else:
            probs = _extract_noul_probs(getattr(decision_obj, "answer", None))
            status = str(getattr(decision_obj, "status", "ok"))
            call_id = getattr(decision_obj, "call_id", None)
            latency_ms = int(getattr(decision_obj, "latency_ms", 0) or 0)
            cost_usd = getattr(decision_obj, "cost_usd_est", None)
            answered_model = (
                getattr(decision_obj, "answered_model", None) or model_name or None
            )

        if len(probs) == len(SEVEN_NOUL_PACK):
            verdict = classify_seven_noul_verdict(probs)
        else:
            verdict = "hold"
            if status == "ok":
                status = "incomplete_noul_pack"
        receipts.append(
            JevSevenNoulReceipt(
                dossier_ref=ref,
                decision=verdict,
                probs=probs,
                call_id=str(call_id) if call_id else None,
                latency_ms=latency_ms,
                cost_usd_est=float(cost_usd) if isinstance(cost_usd, (int, float)) else None,
                model=str(answered_model) if answered_model else None,
                status=status,
            )
        )
    return receipts


def run_embedded_s2_sweep(
    dossiers: Sequence[EvidenceDossier],
    *,
    allow_live_network: bool = True,
    client_fn: Callable[[dict[str, Any]], Any] | None = None,
    timeout_seconds: float = 45.0,
) -> tuple[list[SemanticSuspect], dict[str, Any]]:
    """Uncorked parallel Persona Vesper sweep via HyperSquadRunner on DeepSeek V4.1-1214."""
    if not dossiers:
        return [], {"invoked": False, "reason": "no_dossiers"}

    if client_fn is None:
        if not allow_live_network:
            return [], {"invoked": False, "reason": "offline_mode"}
        if not resolve_openrouter_key():
            return [], {"invoked": False, "reason": "openrouter_key_unavailable"}

    cartridge = IndividualCartridge(
        cartridge_id="vesper_sandbag_inquisitor",
        specialty="semantic_anti_sandbagging_audit",
        system_prompt=_VESPER_SYSTEM_PROMPT,
        reasoning_effort="low",
        routing_mode="standard",
    )

    specs: list[EphemeralMindSpec] = []
    for dossier in dossiers:
        redacted_slice = redact_egress_text(
            json.dumps(
                {
                    "file": dossier.file,
                    "line": dossier.line,
                    "end_line": dossier.end_line,
                    "signals": list(dossier.signals),
                    "snippet": dossier.snippet,
                },
                ensure_ascii=False,
            )
        )
        specs.append(
            EphemeralMindSpec(
                cartridge=cartridge,
                context_slice=redacted_slice,
                max_turns=1,
                output_schema=_VESPER_OUTPUT_SCHEMA,
                model=OPENROUTER_DEEPSEEK_V41_1214_MODEL,
                temperature=0.0,
                timeout_seconds=timeout_seconds,
            )
        )

    runner = HyperSquadRunner(
        model=OPENROUTER_DEEPSEEK_V41_1214_MODEL,
        daily_budget_usd=None,
        redact_egress=True,
        timeout_seconds=timeout_seconds,
    )
    squad_result = runner.run(specs, client_fn=client_fn)

    suspects: list[SemanticSuspect] = []
    for receipt in squad_result.receipts:
        if not receipt.ok:
            continue
        parsed: Any = receipt.output
        if isinstance(parsed, str):
            try:
                parsed = json.loads(parsed)
            except json.JSONDecodeError:
                continue
        if not isinstance(parsed, Mapping):
            continue
        raw_suspects = parsed.get("suspects")
        if not isinstance(raw_suspects, list):
            continue
        for item in raw_suspects:
            if not isinstance(item, Mapping):
                continue
            suspects.append(
                SemanticSuspect(
                    dimension=str(item.get("dimension", "semantic_sandbagging")),
                    file=str(item.get("file", "")),
                    line=int(item.get("line", 1) or 1),
                    excuse_detected=str(item.get("excuse_detected", "")),
                    why_sandbagging=str(item.get("why_sandbagging", "")),
                    rip_out_prescription=str(item.get("rip_out_prescription", "")),
                    severity=str(item.get("severity", "P1")),
                    source_tier="embedded_s2",
                )
            )

    accounting = squad_result.accounting
    summary_receipt: dict[str, Any] = {
        "invoked": True,
        "run_id": squad_result.run_id,
        "model": OPENROUTER_DEEPSEEK_V41_1214_MODEL,
        "total_minds": squad_result.total_minds,
        "succeeded_minds": squad_result.succeeded_minds,
        "failed_minds": squad_result.failed_minds,
        "total_cost_usd": accounting.total_cost_usd,
        "peak_in_flight": accounting.peak_in_flight,
        "wall_clock_ms": round(accounting.wall_clock_ms, 2),
        "portal_chain_verified": squad_result.portal_chain_verified,
    }
    return suspects, summary_receipt


def run_frontier_astra_escalation(
    *,
    repo_root: Path,
    suspects: Sequence[SemanticSuspect],
    escalated_receipts: Sequence[JevSevenNoulReceipt],
    allow_live_network: bool = True,
    astra_runner: Callable[[str, Path], Mapping[str, Any]] | None = None,
    timeout_seconds: int = 240,
) -> dict[str, Any]:
    """Strictly 1-pass bounded gpt-6.3-astra a_1 -> a_2 Dyadic Synthesis escalation."""
    if not suspects and not escalated_receipts:
        return {
            "invoked": False,
            "passes_used": 0,
            "max_passes": ASTRA_MAX_PASSES_PER_AUDIT,
            "reason": "no_escalations_required",
        }

    prompt_payload = {
        "protocol": "a_1 -> a_2 Dyadic Synthesis (Persona Vesper E+ A- C+ N- O+)",
        "instructions": (
            "a_1 has proposed the semantic sandbagging indictments and escalated 7-Noul dossiers below. "
            "As a_2 (Frontier Adversary), cross-examine every 'safety/stability' excuse against real "
            "physical/RFC/Bucket-A laws. Dismiss genuine physical/Bucket-A laws; uphold genuine "
            "sandbagging with concrete file:line rip-out prescriptions."
        ),
        "a1_suspects": [s.to_dict() for s in suspects],
        "escalated_jev_dossiers": [r.to_dict() for r in escalated_receipts],
    }
    prompt_text = redact_egress_text(json.dumps(prompt_payload, indent=2, ensure_ascii=False))

    if astra_runner is not None:
        raw = astra_runner(prompt_text, repo_root)
        return {
            "invoked": True,
            "passes_used": ASTRA_MAX_PASSES_PER_AUDIT,
            "max_passes": ASTRA_MAX_PASSES_PER_AUDIT,
            "session_id": raw.get("session_id"),
            "exit_code": int(raw.get("exit_code", 0)),
            "verdict_markdown": str(raw.get("verdict_markdown", "")),
            "model": str(raw.get("model", "gpt-6.3-astra")),
        }

    if not allow_live_network:
        return {
            "invoked": False,
            "passes_used": 0,
            "max_passes": ASTRA_MAX_PASSES_PER_AUDIT,
            "reason": "offline_mode",
        }

    invoke_script = repo_root / "scripts" / "invoke_astra_portable.py"
    if not invoke_script.is_file():
        invoke_script = Path(__file__).resolve().parents[2] / "scripts" / "invoke_astra_portable.py"
    if not invoke_script.is_file():
        return {
            "invoked": False,
            "passes_used": 0,
            "max_passes": ASTRA_MAX_PASSES_PER_AUDIT,
            "reason": "invoke_astra_portable_not_found",
        }

    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="uncork03_astra_") as tmpdir:
        tmp = Path(tmpdir)
        prompt_file = tmp / "prompt.txt"
        out_file = tmp / "astra_verdict.md"
        meta_file = tmp / "astra_meta.json"
        prompt_file.write_text(prompt_text, encoding="utf-8")

        cmd = [
            sys.executable,
            "-B",
            str(invoke_script),
            "--mode",
            "audit",
            "--cwd",
            str(repo_root),
            "--effort",
            "medium",
            "--pass-index",
            "1",
            "--prompt-file",
            str(prompt_file),
            "-o",
            str(out_file),
            "--meta-json",
            str(meta_file),
            "--timeout",
            str(timeout_seconds),
        ]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=timeout_seconds + 30,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
        except Exception as exc:
            return {
                "invoked": True,
                "passes_used": ASTRA_MAX_PASSES_PER_AUDIT,
                "max_passes": ASTRA_MAX_PASSES_PER_AUDIT,
                "exit_code": -1,
                "session_id": None,
                "error": str(exc),
                "elapsed_s": round(time.perf_counter() - t0, 2),
            }

        meta: dict[str, Any] = {}
        if meta_file.is_file():
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                meta = {}
        verdict_md = out_file.read_text(encoding="utf-8") if out_file.is_file() else ""
        return {
            "invoked": True,
            "passes_used": ASTRA_MAX_PASSES_PER_AUDIT,
            "max_passes": ASTRA_MAX_PASSES_PER_AUDIT,
            "exit_code": proc.returncode,
            "session_id": meta.get("session_id"),
            "model": meta.get("model", "gpt-6.3-astra"),
            "elapsed_s": round(time.perf_counter() - t0, 2),
            "verdict_markdown": redact_egress_text(verdict_md),
        }


def run_frontier_inquisition(
    repo_root: Path | str = ".",
    *,
    target_paths: Sequence[Path | str] | None = None,
    allow_live_network: bool = True,
    offline: bool = False,
    enable_astra: bool = True,
    client_fn: Callable[[dict[str, Any]], Any] | None = None,
    jev_runner: Callable[[dict[str, Any], Sequence[dict[str, str]], str], Any] | None = None,
    astra_runner: Callable[[str, Path], Mapping[str, Any]] | None = None,
) -> FrontierInquisitionResult:
    """Execute the full 4-System Yin-Yang Frontier Sandbag Inquisition."""
    root = Path(repo_root).resolve()
    live_enabled = allow_live_network and not offline
    notes: list[str] = []

    # System 0: Mechanical Evidence Extractor
    scanned_files, dossiers = extract_evidence_dossiers(root, target_paths=target_paths)

    # Embedded System 2: Parallel Persona Vesper micro-minds
    s2_suspects, openrouter_receipt = run_embedded_s2_sweep(
        dossiers,
        allow_live_network=live_enabled,
        client_fn=client_fn,
    )

    # Hosted System 1: Calibrated 7-Noul pack
    jev_receipts = run_jev_seven_noul_pack(
        dossiers,
        repo_root=root,
        allow_live_network=live_enabled,
        jev_runner=jev_runner,
    )

    decision_counts: dict[str, int] = {"act": 0, "escalate": 0, "hold": 0}
    escalated_jev: list[JevSevenNoulReceipt] = []
    for rec in jev_receipts:
        decision_counts[rec.decision] = decision_counts.get(rec.decision, 0) + 1
        if rec.decision == "escalate":
            escalated_jev.append(rec)

    # Frontier System 2: Strictly 1-pass bounded gpt-6.3-astra escalation
    astra_escalation: dict[str, Any]
    if enable_astra and (s2_suspects or escalated_jev):
        astra_escalation = run_frontier_astra_escalation(
            repo_root=root,
            suspects=s2_suspects,
            escalated_receipts=escalated_jev,
            allow_live_network=live_enabled,
            astra_runner=astra_runner,
        )
    else:
        astra_escalation = {
            "invoked": False,
            "passes_used": 0,
            "max_passes": ASTRA_MAX_PASSES_PER_AUDIT,
            "reason": "astra_disabled" if not enable_astra else "no_escalations_required",
        }

    # Honesty Ladder classification
    s2_live = bool(openrouter_receipt.get("invoked")) and int(
        openrouter_receipt.get("succeeded_minds", 0)
    ) > 0
    s1_live = any(r.status == "ok" for r in jev_receipts)
    astra_live = bool(astra_escalation.get("invoked")) and int(
        astra_escalation.get("exit_code", -1)
    ) == 0

    if not live_enabled and client_fn is None and jev_runner is None and astra_runner is None:
        intelligence_tier = "offline_structural_fallback_degraded"
        degraded = True
        full_semantic_pass = False
        notes.append(
            "Offline or network-isolated execution: System 0 structural dossiers only; "
            "not a full semantic anti-sandbagging pass."
        )
    elif s2_live and s1_live and (astra_live or not (s2_suspects or escalated_jev)):
        intelligence_tier = "frontier_4_system_full"
        degraded = False
        full_semantic_pass = True
    elif s2_live and s1_live:
        intelligence_tier = "embedded_s1_s2_live"
        degraded = bool(enable_astra and (s2_suspects or escalated_jev) and not astra_live)
        full_semantic_pass = not degraded
    elif s2_live or s1_live or astra_live:
        intelligence_tier = "partial_live_degraded"
        degraded = True
        full_semantic_pass = False
        notes.append("Partial live intelligence coverage; one or more tiers unavailable.")
    elif not dossiers:
        intelligence_tier = "offline_structural_fallback_degraded" if not live_enabled else "frontier_4_system_full"
        degraded = not live_enabled
        full_semantic_pass = live_enabled
    else:
        intelligence_tier = "offline_structural_fallback_degraded"
        degraded = True
        full_semantic_pass = False
        notes.append(
            "Live API credentials unavailable or transport failed; fell back to System 0 "
            "structural dossiers (degraded, not a full semantic pass)."
        )

    dual_blade_verdicts = build_dual_blade_verdicts(
        dossiers=dossiers,
        suspects=s2_suspects,
        scanned_files=scanned_files,
        full_semantic_pass=full_semantic_pass,
        live_verified=s1_live or s2_live or astra_live,
    )

    return FrontierInquisitionResult(
        intelligence_tier=intelligence_tier,
        degraded=degraded,
        full_semantic_pass=full_semantic_pass,
        scanned_files=scanned_files,
        dossiers=[d.to_dict() for d in dossiers],
        suspects=[s.to_dict() for s in s2_suspects],
        jev_receipts=[r.to_dict() for r in jev_receipts],
        astra_escalation=astra_escalation,
        openrouter_receipt=openrouter_receipt,
        decision_counts=decision_counts,
        dual_blade_verdicts=dual_blade_verdicts,
        notes=notes,
    )


def inquire_repo(
    repo_root: Path | str = ".",
    *,
    target_paths: Sequence[Path | str] | None = None,
    allow_live_network: bool = True,
    offline: bool = False,
    enable_astra: bool = True,
) -> dict[str, Any]:
    """Convenience dict-returning wrapper around ``run_frontier_inquisition``."""
    return run_frontier_inquisition(
        repo_root,
        target_paths=target_paths,
        allow_live_network=allow_live_network,
        offline=offline,
        enable_astra=enable_astra,
    ).to_dict()
