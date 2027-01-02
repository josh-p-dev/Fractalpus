"""Cohesive strangler-fig helpers extracted from ``voi_planner/allocator.py``.

Pure Python 3.10+ stdlib only (with safe fallback for optional threshold imports).
Zero imports from ``voi_planner/allocator.py``.
"""

from __future__ import annotations

import ast
import math
import re
from pathlib import Path
from typing import Any

try:
    from fractalpus.jev_cells.craft_advisor import (
        DEFAULT_ACT_THRESHOLD,
        DEFAULT_HOLD_THRESHOLD,
    )
except Exception:
    DEFAULT_ACT_THRESHOLD = 0.72
    DEFAULT_HOLD_THRESHOLD = 0.28

_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "__pycache__",
        ".venv",
        "venv",
        "node_modules",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".ops",
        "dist",
        "build",
        ".godot",
        ".blood",
    }
)

_TEXT_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py",
        ".md",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".rs",
        ".go",
        ".gd",
        ".tscn",
        ".tres",
        ".godot",
        ".blood",
    }
)

_POLYGLOT_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".rs",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".go",
        ".gd",
        ".tscn",
        ".tres",
        ".godot",
        ".blood",
    }
)

_EPIC_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "into",
        "over",
        "under",
        "all",
        "not",
        "are",
        "was",
        "were",
        "has",
        "have",
        "had",
        "can",
        "will",
        "should",
        "must",
        "add",
        "use",
        "fix",
        "update",
    }
)

_POLYGLOT_FUNC_RE = re.compile(r"\b(?:func|fn|function|def)\s+[A-Za-z_]\w*")
_POLYGLOT_ARROW_RE = re.compile(r"=>")
_POLYGLOT_DECL_TYPE_RE = re.compile(
    r"\b(?:class_name|class|struct|enum|trait|impl|interface|type|service|effect|handler|signal)\b"
)
_POLYGLOT_SECTION_RE = re.compile(r"^\s*\[(?:node|sub_resource)\b")
_POLYGLOT_BRANCH_RE = re.compile(
    r"\b(?:elif|else\s+if|if|match|switch|for|while|loop|try|catch|perform|handle|with)\b"
)
_POLYGLOT_BOOL_OP_RE = re.compile(r"&&|\|\|")

_GODOT_LOAD_RE = re.compile(r"""\b(?:preload|load)\s*\(\s*["'](res://[^"']+)["']""")
_GODOT_EXTENDS_PATH_RE = re.compile(r"""^\s*extends\s+["'](res://[^"']+)["']""")
_GODOT_EXTENDS_NAME_RE = re.compile(r"""^\s*extends\s+([A-Za-z_][A-Za-z0-9_.]*)""")
_GODOT_EXT_RESOURCE_RE = re.compile(
    r"""^\s*\[ext_resource\b[^\]]*\bpath\s*=\s*["'](res://[^"']+)["']"""
)
_GODOT_CLASS_NAME_RE = re.compile(r"""^\s*class_name\s+([A-Za-z_][A-Za-z0-9_]*)""")

_BLOOD_RUST_IMPORT_RE = re.compile(
    r"""^\s*(?:pub(?:\([^)]*\))?\s+)?(?:use|mod|import)\s+([^;{\n]+)"""
)
_BLOOD_EFFECT_CLAUSE_RE = re.compile(
    r"""\b(?:needs|fails)\s+([A-Za-z_][A-Za-z0-9_.,:\s]*)"""
)
_BLOOD_DECL_RE = re.compile(
    r"""^\s*(?:pub\s+)?(?:module|effect|service)\s+([A-Za-z_][A-Za-z0-9_.:]*)"""
)
_BLOOD_RUST_SKIP_TOKENS: frozenset[str] = frozenset(
    {"as", "pub", "self", "super", "crate", "use", "mod", "import", "mut", "dyn"}
)

_TS_JS_IMPORT_RE = re.compile(
    r"""\b(?:import|export)\s+(?:[^'"\n]*?\s+from\s+)?["']([^"']+)["']"""
)
_TS_JS_REQUIRE_RE = re.compile(r"""\brequire\s*\(\s*["']([^"']+)["']\s*\)""")

_GO_IMPORT_SINGLE_RE = re.compile(
    r"""^\s*import\s+(?:[A-Za-z_]\w*\s+)?["']([^"']+)["']"""
)
_GO_IMPORT_GROUP_RE = re.compile(r"""\bimport\s*\((.*?)\)""", re.DOTALL)
_GO_QUOTED_PATH_RE = re.compile(r"""["']([^"']+)["']""")

_BRANCH_NODES = (
    ast.If,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.Try,
    ast.ExceptHandler,
    ast.With,
    ast.AsyncWith,
    ast.BoolOp,
    ast.IfExp,
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
)


def _clamp_prob(p: float, eps: float = 1e-6) -> float:
    return max(eps, min(1.0 - eps, float(p)))


def _validate_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number (not bool)")  # noqa: TRY004
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return result


def _validate_non_negative_float(value: Any, name: str) -> float:
    result = _validate_finite_float(value, name)
    if result < 0.0:
        raise ValueError(f"{name} must be >= 0.0, got {result!r}")
    return result


def _validate_probability(value: Any, name: str) -> float:
    result = _validate_finite_float(value, name)
    if result < 0.0 or result > 1.0:
        raise ValueError(f"{name} must be in [0.0, 1.0], got {result!r}")
    return result


def _parse_finite_unit_prob(val: Any) -> float | None:
    if isinstance(val, bool):
        return 1.0 if val else 0.0
    if isinstance(val, (int, float)):
        fval = float(val)
        if not math.isfinite(fval):
            return None
        return max(0.0, min(1.0, fval))
    return None


def _classify_jev_verdict_string(
    raw_verdict: str,
    prob_hint: float | None = None,
) -> tuple[str, float, str] | None:
    norm = raw_verdict.strip().lower()
    if norm in {"pass", "act", "affirm", "proceed"}:
        return ("PASS", prob_hint if prob_hint is not None else 0.9, "act")
    if norm in {"fail", "hold", "reject"}:
        return ("FAIL", prob_hint if prob_hint is not None else 0.1, "hold")
    if norm in {"cannot_tell", "cannot-tell", "uncertain", "escalate", "abstain"}:
        return ("CANNOT_TELL", prob_hint if prob_hint is not None else 0.5, "escalate")
    return None


def _classify_jev_prob(prob: float) -> tuple[str, float, str]:
    if not math.isfinite(prob):
        return ("CANNOT_TELL", 0.5, "escalate")
    p = max(0.0, min(1.0, float(prob)))
    if p >= DEFAULT_ACT_THRESHOLD:
        return ("PASS", p, "act")
    if p <= DEFAULT_HOLD_THRESHOLD:
        return ("FAIL", p, "hold")
    return ("CANNOT_TELL", p, "escalate")


def _extract_jev_calibration_signal(decision: Any) -> tuple[str, float, str]:
    """Extract (verdict, confidence, admission) from a hosted Jev decision object."""
    raw = getattr(decision, "answer", None)
    if raw is None:
        raw = getattr(decision, "answers", None)

    item: Any = raw
    if isinstance(raw, dict):
        if "answers" in raw and isinstance(raw["answers"], (dict, list)):
            inner = raw["answers"]
            if isinstance(inner, dict):
                item = inner.get("elevated_epistemic_risk")
            else:
                item = next(
                    (
                        entry
                        for entry in inner
                        if isinstance(entry, dict)
                        and entry.get("id") == "elevated_epistemic_risk"
                    ),
                    None,
                )
        elif "elevated_epistemic_risk" in raw:
            item = raw["elevated_epistemic_risk"]
    elif isinstance(raw, list):
        item = next(
            (
                entry
                for entry in raw
                if isinstance(entry, dict)
                and entry.get("id") == "elevated_epistemic_risk"
            ),
            None,
        )

    if item is None:
        return ("CANNOT_TELL", 0.5, "escalate")
    if isinstance(item, bool):
        return ("PASS", 1.0, "act") if item else ("FAIL", 0.0, "hold")
    if isinstance(item, (int, float)):
        return _classify_jev_prob(float(item))
    if isinstance(item, str):
        parsed = _classify_jev_verdict_string(item)
        return parsed if parsed is not None else ("CANNOT_TELL", 0.5, "escalate")
    if isinstance(item, dict):
        prob_hint: float | None = None
        for key in ("noul", "probability", "confidence", "value"):
            if key in item:
                candidate = _parse_finite_unit_prob(item[key])
                if candidate is not None:
                    prob_hint = candidate
                    break
        raw_verdict = item.get("verdict")
        if isinstance(raw_verdict, str):
            parsed = _classify_jev_verdict_string(raw_verdict, prob_hint)
            if parsed is not None:
                return parsed
        if isinstance(item.get("value"), str):
            parsed = _classify_jev_verdict_string(item["value"], prob_hint)
            if parsed is not None:
                return parsed
        if prob_hint is not None:
            return _classify_jev_prob(prob_hint)
        return ("CANNOT_TELL", 0.5, "escalate")

    return ("CANNOT_TELL", 0.5, "escalate")


def shannon_entropy(p: float) -> float:
    """Exact binary Shannon entropy H(p) in bits."""
    p_val = _validate_probability(p, "p")
    if p_val <= 0.0 or p_val >= 1.0:
        return 0.0
    return -(p_val * math.log2(p_val) + (1.0 - p_val) * math.log2(1.0 - p_val))


def expected_information_gain(
    p: float,
    sensitivity: float = 0.85,
    specificity: float = 0.85,
) -> float:
    """Exact Beta-Bernoulli mutual information I(Z; Y) in bits for a noisy scout."""
    p_c = _validate_probability(p, "p")
    s_raw = _validate_probability(sensitivity, "sensitivity")
    c_raw = _validate_probability(specificity, "specificity")
    if p_c <= 0.0 or p_c >= 1.0:
        return 0.0
    s = _clamp_prob(s_raw)
    c = _clamp_prob(c_raw)

    p_y1 = p_c * s + (1.0 - p_c) * (1.0 - c)
    h_y = shannon_entropy(p_y1)
    h_y_given_z = p_c * shannon_entropy(s) + (1.0 - p_c) * shannon_entropy(1.0 - c)
    return max(0.0, h_y - h_y_given_z)


def expected_value_of_sample_information(
    p: float,
    impact_weight: float,
    sensitivity: float = 0.85,
    specificity: float = 0.85,
) -> float:
    """Exact decision-theoretic EVSI for a binary mitigation decision."""
    p_c = _validate_probability(p, "p")
    w = _validate_non_negative_float(impact_weight, "impact_weight")
    s_raw = _validate_probability(sensitivity, "sensitivity")
    c_raw = _validate_probability(specificity, "specificity")
    if w <= 0.0 or p_c <= 0.0 or p_c >= 1.0:
        return 0.0
    s = _clamp_prob(s_raw)
    c = _clamp_prob(c_raw)

    prior_loss = min(p_c, 1.0 - p_c)
    q1 = p_c * s + (1.0 - p_c) * (1.0 - c)
    q0 = 1.0 - q1

    p1 = (p_c * s / q1) if q1 > 1e-12 else p_c
    p0 = (p_c * (1.0 - s) / q0) if q0 > 1e-12 else p_c
    post_loss = q1 * min(p1, 1.0 - p1) + q0 * min(p0, 1.0 - p0)
    return max(0.0, w * (prior_loss - post_loss))


def _analyze_python_source(source: str) -> tuple[int, set[str], float]:
    """Return (ast_complexity, imported_modules, undocumented_ratio)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return 1, set(), 0.5

    complexity = 0
    imports: set[str] = set()
    defs_total = 0
    defs_undoc = 0

    for node in ast.walk(tree):
        if isinstance(node, _BRANCH_NODES):
            complexity += 1
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
                imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imports.add(node.module)
                imports.add(node.module.split(".")[0])
                imports.add(node.module.split(".")[-1])
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defs_total += 1
            if not ast.get_docstring(node):
                defs_undoc += 1

    undoc_ratio = (defs_undoc / defs_total) if defs_total > 0 else 0.0
    return complexity, imports, undoc_ratio


def _add_path_refs(imports: set[str], raw_path: str) -> None:
    """Normalize a resource/module path and add relative, no-ext, and stem refs."""
    cleaned = raw_path.strip().replace("\\", "/")
    cleaned = cleaned.removeprefix("res://")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    while cleaned.startswith("../"):
        cleaned = cleaned[3:]
    cleaned = cleaned.strip("/")
    if not cleaned:
        return
    imports.add(cleaned)
    no_ext = Path(cleaned).with_suffix("").as_posix()
    if no_ext and no_ext != ".":
        imports.add(no_ext)
    stem = Path(cleaned).stem
    if stem:
        imports.add(stem)


def _is_comment_line(stripped: str) -> bool:
    return (
        stripped.startswith("#")
        or stripped.startswith("//")
        or stripped.startswith("/*")
        or stripped.startswith("*")
        or stripped.startswith("///")
        or stripped.startswith("##")
    )


def _analyze_polyglot_source(suffix: str, source: str) -> tuple[int, set[str], float]:
    """Return (estimated_complexity, cross_file_refs, undocumented_ratio)."""
    ext = suffix.lower()
    complexity = 0
    imports: set[str] = set()
    defs_total = 0
    defs_undoc = 0

    lines = source.splitlines()
    prev_was_comment = False

    if ext == ".go":
        for group_match in _GO_IMPORT_GROUP_RE.finditer(source):
            for path_match in _GO_QUOTED_PATH_RE.finditer(group_match.group(1)):
                pkg = path_match.group(1).strip()
                if pkg:
                    imports.add(pkg)
                    last_seg = pkg.rstrip("/").split("/")[-1]
                    if last_seg:
                        imports.add(last_seg)

    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped:
            prev_was_comment = False
            continue
        if _is_comment_line(stripped):
            prev_was_comment = True
            continue

        func_hits = len(_POLYGLOT_FUNC_RE.findall(stripped))
        arrow_hits = len(_POLYGLOT_ARROW_RE.findall(stripped))
        decl_type_hits = len(_POLYGLOT_DECL_TYPE_RE.findall(stripped))
        section_hits = 1 if _POLYGLOT_SECTION_RE.match(stripped) else 0
        branch_hits = len(_POLYGLOT_BRANCH_RE.findall(stripped))
        bool_hits = len(_POLYGLOT_BOOL_OP_RE.findall(stripped))

        complexity += (
            func_hits
            + arrow_hits
            + decl_type_hits
            + section_hits
            + branch_hits
            + bool_hits
        )

        if func_hits > 0 or decl_type_hits > 0:
            is_decl = func_hits > 0 or bool(
                re.match(
                    r"^(?:pub(?:\([^)]*\))?\s+|export\s+|default\s+|abstract\s+|async\s+)*"
                    r"(?:class_name|class|struct|enum|trait|impl|interface|type|service|effect|handler|signal)\b",
                    stripped,
                )
            )
            if is_decl:
                defs_total += 1
                if not prev_was_comment:
                    defs_undoc += 1

        if ext in {".gd", ".tscn", ".tres", ".godot"}:
            for m in _GODOT_LOAD_RE.finditer(stripped):
                _add_path_refs(imports, m.group(1))
            m_ext_res = _GODOT_EXT_RESOURCE_RE.match(stripped)
            if m_ext_res:
                _add_path_refs(imports, m_ext_res.group(1))
            m_ext_path = _GODOT_EXTENDS_PATH_RE.match(stripped)
            if m_ext_path:
                _add_path_refs(imports, m_ext_path.group(1))
            else:
                m_ext_name = _GODOT_EXTENDS_NAME_RE.match(stripped)
                if m_ext_name:
                    ref_name = m_ext_name.group(1).strip()
                    if ref_name:
                        imports.add(ref_name)
                        imports.add(ref_name.split(".")[-1])

        elif ext in {".blood", ".rs"}:
            m_imp = _BLOOD_RUST_IMPORT_RE.match(stripped)
            if m_imp:
                expr = m_imp.group(1).strip()
                expr = expr.split("//", 1)[0].split("#", 1)[0].strip()
                for part in re.split(r"[\s,]+", expr):
                    cleaned = part.strip("(){}*")
                    if not cleaned or cleaned in _BLOOD_RUST_SKIP_TOKENS:
                        continue
                    imports.add(cleaned)
                    for seg in re.split(r"::|/|\.", cleaned):
                        if seg and seg not in _BLOOD_RUST_SKIP_TOKENS:
                            imports.add(seg)
            for m_eff in _BLOOD_EFFECT_CLAUSE_RE.finditer(stripped):
                clause = m_eff.group(1).split("{", 1)[0].split(";", 1)[0]
                for seg in re.split(r"[\s,:]+", clause):
                    if seg and seg not in _BLOOD_RUST_SKIP_TOKENS:
                        imports.add(seg)

        elif ext in {".ts", ".tsx", ".js", ".jsx"}:
            for m_ts in _TS_JS_IMPORT_RE.finditer(stripped):
                _add_path_refs(imports, m_ts.group(1))
            for m_req in _TS_JS_REQUIRE_RE.finditer(stripped):
                _add_path_refs(imports, m_req.group(1))

        elif ext == ".go":
            m_go = _GO_IMPORT_SINGLE_RE.match(stripped)
            if m_go:
                pkg = m_go.group(1).strip()
                if pkg:
                    imports.add(pkg)
                    last_seg = pkg.rstrip("/").split("/")[-1]
                    if last_seg:
                        imports.add(last_seg)

        prev_was_comment = False

    undoc_ratio = (defs_undoc / defs_total) if defs_total > 0 else 0.0
    return complexity, imports, undoc_ratio


def _extract_declared_symbols(suffix: str, source: str) -> set[str]:
    """Extract GDScript class_name and Blood module/effect/service symbols."""
    ext = suffix.lower()
    symbols: set[str] = set()
    if ext == ".gd":
        for line in source.splitlines():
            m = _GODOT_CLASS_NAME_RE.match(line)
            if m:
                symbols.add(m.group(1))
    elif ext == ".blood":
        for line in source.splitlines():
            m = _BLOOD_DECL_RE.match(line)
            if m:
                full = m.group(1).strip()
                if full:
                    symbols.add(full)
                    for seg in re.split(r"::|\.", full):
                        if seg:
                            symbols.add(seg)
    return symbols


def _tokenize_epic_keywords(epic_description: str) -> frozenset[str]:
    """Tokenize meaningful lowercase keywords (len >= 3, excluding stopwords)."""
    if not epic_description or not epic_description.strip():
        return frozenset()
    tokens = re.findall(r"[a-z0-9]+", epic_description.lower())
    return frozenset(t for t in tokens if len(t) >= 3 and t not in _EPIC_STOPWORDS)


def _index_symbol(stem_to_ids: dict[str, list[str]], key: str, rel: str) -> None:
    if not key:
        return
    bucket = stem_to_ids.setdefault(key, [])
    if rel not in bucket:
        bucket.append(rel)


__all__ = [
    "DEFAULT_ACT_THRESHOLD",
    "DEFAULT_HOLD_THRESHOLD",
    "_BLOOD_DECL_RE",
    "_BLOOD_EFFECT_CLAUSE_RE",
    "_BLOOD_RUST_IMPORT_RE",
    "_BLOOD_RUST_SKIP_TOKENS",
    "_BRANCH_NODES",
    "_EPIC_STOPWORDS",
    "_GODOT_CLASS_NAME_RE",
    "_GODOT_EXTENDS_NAME_RE",
    "_GODOT_EXTENDS_PATH_RE",
    "_GODOT_EXT_RESOURCE_RE",
    "_GODOT_LOAD_RE",
    "_GO_IMPORT_GROUP_RE",
    "_GO_IMPORT_SINGLE_RE",
    "_GO_QUOTED_PATH_RE",
    "_POLYGLOT_ARROW_RE",
    "_POLYGLOT_BOOL_OP_RE",
    "_POLYGLOT_BRANCH_RE",
    "_POLYGLOT_DECL_TYPE_RE",
    "_POLYGLOT_EXTENSIONS",
    "_POLYGLOT_FUNC_RE",
    "_POLYGLOT_SECTION_RE",
    "_SKIP_DIRS",
    "_TEXT_EXTENSIONS",
    "_TS_JS_IMPORT_RE",
    "_TS_JS_REQUIRE_RE",
    "_add_path_refs",
    "_analyze_polyglot_source",
    "_analyze_python_source",
    "_clamp_prob",
    "_classify_jev_prob",
    "_classify_jev_verdict_string",
    "_extract_declared_symbols",
    "_extract_jev_calibration_signal",
    "_index_symbol",
    "_is_comment_line",
    "_parse_finite_unit_prob",
    "_tokenize_epic_keywords",
    "_validate_finite_float",
    "_validate_non_negative_float",
    "_validate_probability",
    "expected_information_gain",
    "expected_value_of_sample_information",
    "shannon_entropy",
]
