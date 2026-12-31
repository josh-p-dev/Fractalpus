"""Strangler-Fig modularization planner and safe dry-run/staged executor.

Pure Python 3.10+ stdlib implementation with zero external dependencies.
"""

from __future__ import annotations

import ast
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "1.0.0"

_EXT_TO_LANGUAGE: dict[str, str] = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".rs": "rust",
    ".go": "go",
    ".gd": "gdscript",
    ".blood": "blood",
}

_LANGUAGE_EXT: dict[str, str] = {
    "python": ".py",
    "typescript": ".ts",
    "javascript": ".js",
    "rust": ".rs",
    "go": ".go",
    "gdscript": ".gd",
    "blood": ".blood",
}

_PY_DEF_RE = re.compile(r"^(?:async\s+)?(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_TS_JS_DEF_RE = re.compile(
    r"^(?:export\s+)?(?:default\s+)?(?:async\s+)?"
    r"(?:function\*?|class|interface|type|enum|const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\b"
)
_RUST_DEF_RE = re.compile(
    r"^(?:pub(?:\([^)]*\))?\s+)?(?:async\s+|unsafe\s+|const\s+)*"
    r"(?:fn|struct|enum|trait|type|mod|impl)\s+([A-Za-z_][A-Za-z0-9_]*)\b"
)
_GO_DEF_RE = re.compile(
    r"^(?:func\s+(?:\([^)]*\)\s*)?|type\s+|const\s+|var\s+)([A-Za-z_][A-Za-z0-9_]*)\b"
)
_GD_DEF_RE = re.compile(r"^(?:static\s+)?(?:func|class|signal|enum)\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_BLOOD_DEF_RE = re.compile(
    r"^(?:(?:pub(?:\([^)]*\))?|priv)\s+)?(?:(?:shareable|async|unsafe|const)\s+)*"
    r"(?:fn|service|effect|handler|layer|struct|enum|trait|impl)\s+([A-Za-z_][A-Za-z0-9_]*)\b"
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _emit_architect_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if detail and detail.get("dry_run"):
        return None
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR")
    if env_ops:
        eff_ops: Path | str = env_ops
    elif ops_dir is not None and Path(ops_dir).is_dir():
        eff_ops = ops_dir
    else:
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.architect.strangler_planner"
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0 if effective else 1,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"architect:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _resolve_within_repo(repo_root: Path, raw_path: str | Path, *, label: str) -> Path:
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = repo_root / candidate
    resolved = candidate.resolve()
    try:
        resolved.relative_to(repo_root)
    except ValueError as exc:
        raise ValueError(f"{label} resolves outside repo_root: {raw_path}") from exc
    return resolved


def _extract_python_symbols(text: str) -> list[dict[str, Any]]:
    lines = text.splitlines()
    total_lines = max(1, len(lines))
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return _extract_regex_symbols(text, _PY_DEF_RE, kind_fallback="def")

    symbols: list[dict[str, Any]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            start = int(getattr(node, "lineno", 1))
            end = int(getattr(node, "end_lineno", start))
            kind = "class" if isinstance(node, ast.ClassDef) else "function"
            symbols.append(
                {
                    "name": node.name,
                    "kind": kind,
                    "start_line": start,
                    "end_line": min(max(end, start), total_lines),
                }
            )
    return symbols


def _extract_regex_symbols(
    text: str,
    pattern: re.Pattern[str],
    *,
    kind_fallback: str = "symbol",
) -> list[dict[str, Any]]:
    lines = text.splitlines()
    total_lines = max(1, len(lines))
    raw: list[tuple[str, int]] = []
    for idx, line in enumerate(lines, start=1):
        if line[:1] in (" ", "\t"):
            continue
        match = pattern.match(line)
        if match:
            raw.append((match.group(1), idx))

    symbols: list[dict[str, Any]] = []
    for i, (name, start) in enumerate(raw):
        end = raw[i + 1][1] - 1 if i + 1 < len(raw) else total_lines
        symbols.append(
            {
                "name": name,
                "kind": kind_fallback,
                "start_line": start,
                "end_line": max(start, end),
            }
        )
    return symbols


def _extract_class_methods(
    text: str,
    class_sym: dict[str, Any],
    language: str,
) -> list[dict[str, Any]]:
    """Extract methods inside a single large class symbol for splitting."""
    cls_name = class_sym["name"]
    cls_start = class_sym["start_line"]
    cls_end = class_sym["end_line"]
    lines = text.splitlines()
    total_lines = max(1, len(lines))

    if language == "python":
        try:
            tree = ast.parse(text)
        except SyntaxError:
            tree = None
        if tree is not None:
            for node in tree.body:
                if isinstance(node, ast.ClassDef) and node.name == cls_name:
                    methods: list[dict[str, Any]] = []
                    for item in node.body:
                        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            m_start = int(getattr(item, "lineno", cls_start))
                            m_end = int(getattr(item, "end_lineno", m_start))
                            methods.append(
                                {
                                    "name": f"{cls_name}.{item.name}",
                                    "kind": "method",
                                    "start_line": m_start,
                                    "end_line": min(max(m_end, m_start), total_lines),
                                }
                            )
                    return methods

    # Lightweight regex fallback for non-Python or unparseable Python classes.
    method_re = re.compile(
        r"^[ \t]+(?:(?:public|private|protected|static|async|pub(?:\([^)]*\))?)\s+)*"
        r"(?:def|fn|function\*?)?\s*([A-Za-z_$][A-Za-z0-9_$]*)\s*\("
    )
    raw: list[tuple[str, int]] = []
    for idx in range(cls_start, min(cls_end, total_lines)):
        line = lines[idx]
        match = method_re.match(line)
        if match:
            name = match.group(1)
            if name not in ("if", "for", "while", "switch", "match", "return", "catch"):
                raw.append((name, idx + 1))

    methods = []
    for i, (name, start) in enumerate(raw):
        end = raw[i + 1][1] - 1 if i + 1 < len(raw) else min(cls_end, total_lines)
        methods.append(
            {
                "name": f"{cls_name}.{name}",
                "kind": "method",
                "start_line": start,
                "end_line": max(start, end),
            }
        )
    return methods


def _extract_symbols(text: str, language: str) -> list[dict[str, Any]]:
    if language == "python":
        return _extract_python_symbols(text)
    if language in ("typescript", "javascript"):
        return _extract_regex_symbols(text, _TS_JS_DEF_RE, kind_fallback="export")
    if language == "rust":
        return _extract_regex_symbols(text, _RUST_DEF_RE, kind_fallback="item")
    if language == "go":
        return _extract_regex_symbols(text, _GO_DEF_RE, kind_fallback="decl")
    if language == "gdscript":
        return _extract_regex_symbols(text, _GD_DEF_RE, kind_fallback="decl")
    if language == "blood":
        return _extract_regex_symbols(text, _BLOOD_DEF_RE, kind_fallback="item")
    return []


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", value).strip("_").lower()
    return slug or "core"


def _registration_contract(language: str, cells_dir_rel: str, facade_rel: str) -> dict[str, Any]:
    if language == "python":
        entry_file = f"{cells_dir_rel}/__init__.py"
        mechanism = "auto-export __all__ from sibling cell modules via importlib"
    elif language == "typescript":
        entry_file = f"{cells_dir_rel}/index.ts"
        mechanism = "barrel re-export (`export * from './<cell>'`)"
    elif language == "javascript":
        entry_file = f"{cells_dir_rel}/index.js"
        mechanism = "barrel re-export (`export * from './<cell>.js'`)"
    elif language == "rust":
        entry_file = f"{cells_dir_rel}/mod.rs"
        mechanism = "module registry (`pub mod <cell>; pub use <cell>::*;`)"
    elif language == "gdscript":
        entry_file = f"{cells_dir_rel}/index.gd"
        mechanism = "preload() cell scripts with class_name facade delegation"
    elif language == "blood":
        entry_file = f"{cells_dir_rel}/mod.blood"
        mechanism = "module registry (`mod <cell>; pub use <cell>::*;` / `package.blood` module registration)"
    else:
        entry_file = f"{cells_dir_rel}/doc.go"
        mechanism = "Go package files sharing the same package declaration"

    return {
        "language": language,
        "entry_file": entry_file,
        "facade_path": facade_rel,
        "mechanism": mechanism,
        "disjoint_ownership": True,
    }


_DOMAIN_STOP_TOKENS: frozenset[str] = frozenset(
    {
        "get",
        "set",
        "run",
        "make",
        "is",
        "has",
        "to",
        "from",
        "init",
        "main",
        "helper",
        "util",
        "handle",
        "test",
        "parse",
        "build",
        "load",
        "save",
        "format",
        "check",
        "validate",
        "emit",
        "print",
        "read",
        "write",
        "find",
        "list",
        "create",
        "delete",
        "update",
        "cmd",
        "core",
        "cli",
    }
)

_CAMEL_PREFIX_RE = re.compile(r"^([A-Z]?[a-z0-9]+|[A-Z]+(?=[A-Z][a-z]|$))")


def _extract_domain_token(name: str) -> str | None:
    """Extract a cohesive domain/command prefix token from a symbol name."""
    stripped = name.lstrip("_")
    if not stripped:
        return None
    lower_stripped = stripped.lower()
    if lower_stripped.startswith("cmd_"):
        remainder = lower_stripped[4:].lstrip("_")
        if not remainder:
            return None
        segment = remainder.split("_", 1)[0]
        slug = re.sub(r"[^a-z0-9]+", "", segment)
        return slug or None

    if "_" in stripped:
        head = stripped.split("_", 1)[0]
    else:
        match = _CAMEL_PREFIX_RE.match(stripped)
        head = match.group(1) if match else stripped

    token = re.sub(r"[^a-z0-9]+", "", head.lower())
    if len(token) < 2 or token in _DOMAIN_STOP_TOKENS:
        return None
    return token


def rank_strangler_hotspots(
    candidates: list[dict[str, Any]] | tuple[dict[str, Any], ...],
) -> list[dict[str, Any]]:
    """Deterministically rank Strangler-Fig hotspot candidates by coupling and LOC.

    Pure-stdlib ranking with no invented numeric caps. Handles empty,
    single-file, and tied-score inputs cleanly with deterministic path
    tie-breaking.
    """
    normalized: list[dict[str, Any]] = []
    for item in candidates:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or item.get("target_file") or "").replace("\\", "/")
        if not path:
            continue
        coupling = float(item.get("contention_score") or 0.0)
        fan_in = int(item.get("import_fan_in") or 0)
        lines = int(item.get("lines") or 0)
        entry = dict(item)
        entry["path"] = path
        entry["contention_score"] = coupling
        entry["import_fan_in"] = fan_in
        entry["lines"] = lines
        normalized.append(entry)

    normalized.sort(
        key=lambda row: (
            -float(row["contention_score"]),
            -int(row["import_fan_in"]),
            -int(row["lines"]),
            str(row["path"]),
        )
    )
    return normalized


def _balanced_chunk_buckets(symbols: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    n = len(symbols)
    if n == 0:
        return []
    if n <= 3:
        num_cells = n
    elif n <= 8:
        num_cells = min(3, n)
    else:
        num_cells = min(6, max(3, (n + 2) // 3))

    total_sym_lines = sum(max(1, s["end_line"] - s["start_line"] + 1) for s in symbols)
    target_per_cell = max(1, total_sym_lines / num_cells)

    buckets: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    current_lines = 0

    for idx, sym in enumerate(symbols):
        sym_lines = max(1, sym["end_line"] - sym["start_line"] + 1)
        remaining_syms = n - idx
        remaining_buckets = num_cells - len(buckets)
        if (
            current
            and len(buckets) + 1 < num_cells
            and current_lines >= target_per_cell
            and remaining_syms >= remaining_buckets
        ):
            buckets.append(current)
            current = []
            current_lines = 0
        current.append(sym)
        current_lines += sym_lines
    if current:
        buckets.append(current)
    return buckets


def _group_symbols_into_cells(
    symbols: list[dict[str, Any]],
    *,
    total_lines: int,
    stem: str,
    cells_dir_rel: str,
    ext: str,
) -> list[dict[str, Any]]:
    if not symbols:
        cell_name = f"{_slugify(stem)}_core"
        cell_path = f"{cells_dir_rel}/{cell_name}{ext}"
        return [
            {
                "cell_name": cell_name,
                "cell_path": cell_path,
                "symbols": [],
                "start_line": 1,
                "end_line": max(1, total_lines),
                "est_lines": max(1, total_lines),
                "owned_glob": cell_path,
                "disjoint": True,
            }
        ]

    labeled_buckets: list[tuple[str, list[dict[str, Any]]]] = []
    used_domain_clustering = False

    if len(symbols) >= 12:
        family_indices: dict[str, list[int]] = {}
        for idx, sym in enumerate(symbols):
            token = _extract_domain_token(sym["name"])
            if token is not None:
                family_indices.setdefault(token, []).append(idx)

        qualifying = [
            (domain, idxs) for domain, idxs in family_indices.items() if len(idxs) >= 3
        ]
        if qualifying:
            used_domain_clustering = True
            grouped_indices: set[int] = set()
            for domain, idxs in qualifying:
                grouped_indices.update(idxs)
                labeled_buckets.append((_slugify(domain), [symbols[i] for i in idxs]))

            remaining = [sym for idx, sym in enumerate(symbols) if idx not in grouped_indices]
            if remaining:
                for bucket in _balanced_chunk_buckets(remaining):
                    labeled_buckets.append((_slugify(bucket[0]["name"]), bucket))

    if not used_domain_clustering:
        for bucket in _balanced_chunk_buckets(symbols):
            labeled_buckets.append((_slugify(bucket[0]["name"]), bucket))

    used_names: set[str] = set()
    cells: list[dict[str, Any]] = []
    for i, (label, bucket) in enumerate(labeled_buckets, start=1):
        base_name = f"cell_{i:02d}_{label}"
        cell_name = base_name
        suffix = 2
        while cell_name in used_names:
            cell_name = f"{base_name}_{suffix}"
            suffix += 1
        used_names.add(cell_name)

        start_line = min(s["start_line"] for s in bucket)
        end_line = max(s["end_line"] for s in bucket)
        est_lines = sum(max(1, s["end_line"] - s["start_line"] + 1) for s in bucket)
        cell_path = f"{cells_dir_rel}/{cell_name}{ext}"
        cells.append(
            {
                "cell_name": cell_name,
                "cell_path": cell_path,
                "symbols": [s["name"] for s in bucket],
                "start_line": start_line,
                "end_line": end_line,
                "est_lines": est_lines,
                "owned_glob": cell_path,
                "disjoint": True,
            }
        )
    return cells


def plan_strangler_split(
    target_file: str | Path,
    *,
    repo_path: str | Path = ".",
    cells_dir: str | Path | None = None,
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Build a non-destructive Strangler-Fig decomposition blueprint."""
    repo_root = Path(repo_path).resolve()
    target_path = _resolve_within_repo(repo_root, target_file, label="target_file")

    if not target_path.exists():
        raise FileNotFoundError(f"target_file does not exist: {target_path}")
    if target_path.is_dir():
        raise ValueError(f"target_file must be a file, not a directory: {target_path}")

    ext = target_path.suffix.lower()
    language = _EXT_TO_LANGUAGE.get(ext)
    if language is None:
        supported = ", ".join(sorted(_EXT_TO_LANGUAGE))
        raise ValueError(f"Unsupported extension '{ext}'. Supported: {supported}")

    if cells_dir is None:
        cells_dir_path = (target_path.parent / f"{target_path.stem}_cells").resolve()
    else:
        cells_dir_path = _resolve_within_repo(repo_root, cells_dir, label="cells_dir")

    target_rel = target_path.relative_to(repo_root).as_posix()
    cells_dir_rel = cells_dir_path.relative_to(repo_root).as_posix()

    text = target_path.read_text(encoding="utf-8", errors="replace")
    total_lines = len(text.splitlines())
    symbols = _extract_symbols(text, language)
    if len(symbols) == 1 and symbols[0]["kind"] == "class":
        cls_span = symbols[0]["end_line"] - symbols[0]["start_line"] + 1
        methods = _extract_class_methods(text, symbols[0], language)
        if len(methods) >= 6 or (cls_span >= 200 and len(methods) >= 2):
            symbols = methods
    cell_ext = ext if ext in _LANGUAGE_EXT.values() else _LANGUAGE_EXT[language]

    cells = _group_symbols_into_cells(
        symbols,
        total_lines=total_lines,
        stem=target_path.stem,
        cells_dir_rel=cells_dir_rel,
        ext=cell_ext,
    )

    facade_exports = [sym for cell in cells for sym in cell["symbols"]]
    reg_contract = _registration_contract(language, cells_dir_rel, target_rel)

    if emit_ledger:
        _emit_architect_decision_effect(
            action="plan_strangler_split",
            consumer_id="architect.strangler_applier",
            activation_mechanism="fractalpus/architect/strangler_planner.py:plan_strangler_split",
            before=f"unplanned_file:{target_rel}",
            after=f"strangler_plan_ready:cells={len(cells)},symbols={len(symbols)}",
            receipt_id=f"plan:{target_rel}:{total_lines}",
            effective=True,
            ops_dir=repo_root / ".ops",
            detail={
                "target_file": target_rel,
                "language": language,
                "symbol_count": len(symbols),
                "cell_count": len(cells),
            },
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "repo_root": str(repo_root),
        "target_file": target_rel,
        "language": language,
        "lines": total_lines,
        "facade_path": target_rel,
        "cells_dir": cells_dir_rel,
        "registration_contract": reg_contract,
        "cells": cells,
        "facade_exports": facade_exports,
        "verification_steps": [
            f"Run existing unit tests covering `{target_rel}` before moving symbols.",
            f"Create `{reg_contract['entry_file']}` implementing: {reg_contract['mechanism']}.",
            "Extract one cell at a time and re-export all symbols via the facade.",
            "Confirm zero behavioral diff and unchanged public exports.",
        ],
        "rollback_strategy": (
            f"Restore `{target_rel}` from backup manifest (or `git checkout -- {target_rel}`) "
            f"and remove `{cells_dir_rel}/`."
        ),
        "safety_checks": {
            "non_destructive_plan": True,
            "disjoint_cell_globs": True,
            "preserves_facade_path": True,
            "symbol_count": len(symbols),
            "cell_count": len(cells),
        },
    }


def format_plan_markdown(plan: dict[str, Any]) -> str:
    """Render a Strangler-Fig blueprint as readable Markdown."""
    reg = plan.get("registration_contract", {})
    lines = [
        f"# Strangler-Fig Plan: `{plan.get('target_file', '')}`",
        "",
        f"- **Language:** {plan.get('language', 'unknown')}",
        f"- **Lines:** {plan.get('lines', 0)}",
        f"- **Facade:** `{plan.get('facade_path', '')}`",
        f"- **Cells Directory:** `{plan.get('cells_dir', '')}`",
        f"- **Registration Entry:** `{reg.get('entry_file', '')}` ({reg.get('mechanism', '')})",
        "",
        "## Planned Cells",
        "",
        "| Cell | Path | Lines | Est. LOC | Symbols |",
        "| --- | --- | --- | --- | --- |",
    ]
    for cell in plan.get("cells", []):
        syms = ", ".join(f"`{s}`" for s in cell.get("symbols", [])) or "_(module body)_"
        span = f"{cell.get('start_line', 0)}-{cell.get('end_line', 0)}"
        lines.append(
            f"| `{cell.get('cell_name', '')}` | `{cell.get('cell_path', '')}` "
            f"| {span} | {cell.get('est_lines', 0)} | {syms} |"
        )

    lines.extend(["", "## Verification Steps", ""])
    for step in plan.get("verification_steps", []):
        lines.append(f"1. {step}")

    lines.extend(
        [
            "",
            "## Rollback Strategy",
            "",
            str(plan.get("rollback_strategy", "")),
        ]
    )
    return "\n".join(lines) + "\n"


def _check_git_status(repo_root: Path) -> tuple[bool, bool]:
    """Return (is_git_repo, is_clean)."""
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False, False
    if proc.returncode != 0:
        return False, False
    return True, proc.stdout.strip() == ""


def _write_backup_manifest(
    repo_root: Path,
    backup_root: Path,
    targets: list[str],
) -> dict[str, Any]:
    backup_root.mkdir(parents=True, exist_ok=True)
    entries: list[dict[str, Any]] = []
    for rel_path in targets:
        src = repo_root / rel_path
        if not src.exists() or not src.is_file():
            continue
        raw = src.read_bytes()
        dst = backup_root / rel_path
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        entries.append(
            {
                "path": rel_path,
                "backup_path": str(dst),
                "size_bytes": len(raw),
                "sha256": _sha256_bytes(raw),
            }
        )
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "repo_root": str(repo_root),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "files": entries,
    }
    manifest_path = backup_root / "backup_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def _rollback_staged(created_files: list[Path], manifest: dict[str, Any]) -> None:
    repo_root = Path(manifest.get("repo_root", "."))
    for path in reversed(created_files):
        try:
            if path.is_file() or path.is_symlink():
                path.unlink(missing_ok=True)
        except OSError:
            pass
    for entry in manifest.get("files", []):
        src = Path(entry["backup_path"])
        dst = repo_root / entry["path"]
        try:
            if src.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        except OSError:
            pass


def modularize_repo(
    repo_path: str | Path = ".",
    *,
    targets: list[str | Path] | None = None,
    dry_run: bool = True,
    top_n: int = 3,
    verify_cmd: str | None = None,
    backup_dir: str | Path | None = None,
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Scan contention, plan Strangler-Fig splits, and optionally stage artifacts safely."""
    from .contention_radar import scan_contention

    repo_root = Path(repo_path).resolve()
    is_git_repo, git_clean = _check_git_status(repo_root)

    radar = scan_contention(repo_root, top_n=max(1, top_n), emit_ledger=False)
    top_locks = radar.get("top_locks", []) if isinstance(radar, dict) else []
    swarm_score = radar.get("swarm_parallelism_score", 0.0) if isinstance(radar, dict) else 0.0

    if targets is not None:
        candidate_targets = [str(t) for t in targets]
    else:
        candidate_targets = [
            item["path"]
            for item in top_locks
            if isinstance(item, dict) and isinstance(item.get("path"), str)
        ][: max(0, top_n)]

    plans: list[dict[str, Any]] = []
    for target in candidate_targets:
        try:
            plans.append(plan_strangler_split(target, repo_path=repo_root, emit_ledger=False))
        except (FileNotFoundError, ValueError):
            continue

    if dry_run:
        return {
            "schema_version": SCHEMA_VERSION,
            "repo_root": str(repo_root),
            "dry_run": True,
            "ok": True,
            "git_clean": git_clean,
            "swarm_parallelism_score": swarm_score,
            "top_locks": top_locks,
            "plans": plans,
            "staged_files": [],
            "backup_dir": None,
            "backup_manifest": None,
            "verification_result": None,
            "blocked_reason": None,
        }

    # Fail closed on dirty git worktree, or non-git repo without explicit backup_dir.
    if is_git_repo and not git_clean:
        if emit_ledger:
            _emit_architect_decision_effect(
                action="modularize_repo",
                consumer_id="architect.cli.modularize",
                activation_mechanism="fractalpus/architect/__main__.py:modularize",
                before=f"repo_targets:{len(plans)}",
                after="modularize_blocked:dirty_worktree",
                receipt_id=f"modularize_blocked:{repo_root.name}:dirty_worktree",
                effective=False,
                ops_dir=repo_root / ".ops",
                detail={"dry_run": False, "target_count": len(plans), "blocked_reason": "dirty_worktree"},
            )
        return {
            "schema_version": SCHEMA_VERSION,
            "repo_root": str(repo_root),
            "dry_run": False,
            "ok": False,
            "git_clean": False,
            "swarm_parallelism_score": swarm_score,
            "top_locks": top_locks,
            "plans": plans,
            "staged_files": [],
            "backup_dir": None,
            "backup_manifest": None,
            "verification_result": None,
            "blocked_reason": "dirty_worktree",
        }
    if not is_git_repo and backup_dir is None:
        if emit_ledger:
            _emit_architect_decision_effect(
                action="modularize_repo",
                consumer_id="architect.cli.modularize",
                activation_mechanism="fractalpus/architect/__main__.py:modularize",
                before=f"repo_targets:{len(plans)}",
                after="modularize_blocked:dirty_worktree",
                receipt_id=f"modularize_blocked:{repo_root.name}:dirty_worktree",
                effective=False,
                ops_dir=repo_root / ".ops",
                detail={"dry_run": False, "target_count": len(plans), "blocked_reason": "dirty_worktree"},
            )
        return {
            "schema_version": SCHEMA_VERSION,
            "repo_root": str(repo_root),
            "dry_run": False,
            "ok": False,
            "git_clean": False,
            "swarm_parallelism_score": swarm_score,
            "top_locks": top_locks,
            "plans": plans,
            "staged_files": [],
            "backup_dir": None,
            "backup_manifest": None,
            "verification_result": None,
            "blocked_reason": "dirty_worktree",
        }

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if backup_dir is not None:
        backup_root = Path(backup_dir).resolve()
    else:
        backup_root = repo_root / ".ops" / "architect_backups" / timestamp

    planned_targets = [plan["target_file"] for plan in plans]
    manifest = _write_backup_manifest(repo_root, backup_root, planned_targets)

    staged_paths: list[Path] = []
    staged_rel: list[str] = []
    plans_dir = repo_root / ".ops" / "architect_plans"
    plans_dir.mkdir(parents=True, exist_ok=True)

    for plan in plans:
        slug = _slugify(plan["target_file"])
        plan_file = plans_dir / f"{slug}.json"
        plan_file.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
        staged_paths.append(plan_file)
        staged_rel.append(plan_file.relative_to(repo_root).as_posix())

        contract_dir = repo_root / plan["cells_dir"]
        contract_dir.mkdir(parents=True, exist_ok=True)
        contract_file = contract_dir / "CELL_CONTRACT.json"
        contract_payload = {
            "schema_version": SCHEMA_VERSION,
            "target_file": plan["target_file"],
            "registration_contract": plan["registration_contract"],
            "cells": plan["cells"],
        }
        contract_file.write_text(json.dumps(contract_payload, indent=2) + "\n", encoding="utf-8")
        staged_paths.append(contract_file)
        staged_rel.append(contract_file.relative_to(repo_root).as_posix())

    verification_result: dict[str, Any] | None = None
    ok = True
    blocked_reason: str | None = None

    if verify_cmd:
        cmd_parts = shlex.split(verify_cmd)
        try:
            proc = subprocess.run(
                cmd_parts,
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=120,
                shell=False,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            verification_result = {
                "command": verify_cmd,
                "returncode": proc.returncode,
                "stdout": proc.stdout,
                "stderr": proc.stderr,
                "ok": proc.returncode == 0,
            }
            if proc.returncode != 0:
                _rollback_staged(staged_paths, manifest)
                ok = False
                blocked_reason = "verification_failed"
        except (OSError, subprocess.TimeoutExpired) as exc:
            verification_result = {
                "command": verify_cmd,
                "returncode": -1,
                "stdout": "",
                "stderr": str(exc),
                "ok": False,
            }
            _rollback_staged(staged_paths, manifest)
            ok = False
            blocked_reason = "verification_failed"

    if emit_ledger:
        _emit_architect_decision_effect(
            action="modularize_repo",
            consumer_id="architect.cli.modularize",
            activation_mechanism="fractalpus/architect/__main__.py:modularize",
            before=f"repo_targets:{len(plans)}",
            after=f"staged:files={len(staged_rel)}" if ok else f"rolled_back:{blocked_reason}",
            receipt_id=f"modularize:{repo_root.name}:{timestamp}",
            effective=ok,
            ops_dir=repo_root / ".ops",
            detail={
                "dry_run": False,
                "target_count": len(plans),
                "staged_count": len(staged_rel),
                "blocked_reason": blocked_reason,
            },
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "repo_root": str(repo_root),
        "dry_run": False,
        "ok": ok,
        "git_clean": git_clean,
        "swarm_parallelism_score": swarm_score,
        "top_locks": top_locks,
        "plans": plans,
        "staged_files": staged_rel,
        "backup_dir": str(backup_root),
        "backup_manifest": manifest,
        "verification_result": verification_result,
        "blocked_reason": blocked_reason,
    }
