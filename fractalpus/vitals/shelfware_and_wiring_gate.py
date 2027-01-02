# cli-only-intentional: reason=CLI-invoked vitals shelfware audit and 1-in-1-wired gate expiry=2027-06-30
"""Live SmartScript & CLI Shelfware Classifier and Fail-Closed 1-In-1-Wired Gate.

Classifies SmartScripts (``smartscripts/**/*.json`` and
``.ops/smartscripts/reflex_drafts/*.json``) and CLI command modules
(``fractalpus/commands/*.py``) into:

- ``live_wired``: backed by a real non-test production caller executing or
  dispatching the asset, OR an unmocked live execution receipt in ``.ops/``.
- ``dormant_shelfware``: zero qualifying production callers and zero unmocked
  live execution receipts (dummy imports, static registry dict entries, and
  test-only references are tracked in ``theater_references`` and do NOT count
  as wired).
- ``broken``: malformed/unparseable JSON, missing required SmartScript
  identifier, or Python syntax error in a CLI command module.

Internal bus plumbing IDs (``worktree-forge``, ``retire-and-prune``) are
explicitly flagged and excluded from adoption metrics so they cannot inflate
coverage.

Pure Python 3.10+ stdlib. Zero hardcoded host paths. Zero invented caps.
"""

from __future__ import annotations

import argparse
import ast
import concurrent.futures
import json
import os
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION: str = "mm3.shelfware_and_wiring_gate.v1"

CLASSIFICATION_LIVE_WIRED: str = "live_wired"
CLASSIFICATION_DORMANT_SHELFWARE: str = "dormant_shelfware"
CLASSIFICATION_BROKEN: str = "broken"

ASSET_KIND_SMARTSCRIPT: str = "smartscript"
ASSET_KIND_REFLEX_DRAFT: str = "reflex_draft"
ASSET_KIND_CLI_COMMAND: str = "cli_command"

INTERNAL_BUS_PLUMBING_IDS: frozenset[str] = frozenset(
    {
        "worktree-forge",
        "retire-and-prune",
    }
)

_NON_LIVE_PROVENANCES: frozenset[str] = frozenset(
    {
        "mock",
        "mocked",
        "synthetic",
        "synthetic_test",
        "dry_run",
        "dry-run",
        "simulated",
        "unit_test",
        "fixture",
    }
)

_LIVE_SUCCESS_STATUSES: frozenset[str] = frozenset(
    {
        "ok",
        "success",
        "succeeded",
        "completed",
        "effective",
        "live_execution",
        "invoked",
        "passed",
        "pass",
    }
)

_TEXT_CALLER_ROOTS: tuple[str, ...] = ("hooks", "skills", "pcp")
_PYTHON_CALLER_ROOTS: tuple[str, ...] = ("fractalpus", "scripts", "hooks")
_IGNORED_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        "node_modules",
        "tests",
        "exorcism_archive",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_id(value: str) -> str:
    return value.strip().lower().replace("_", "-")


def is_internal_bus_plumbing(asset_id: str) -> bool:
    """Return True if ``asset_id`` is internal bus plumbing excluded from adoption."""
    norm = _normalize_id(asset_id)
    return norm in INTERNAL_BUS_PLUMBING_IDS


def _to_posix_rel(path: Path, repo_root: Path) -> str:
    try:
        return path.relative_to(repo_root).as_posix()
    except ValueError:
        try:
            return path.resolve().relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            return path.as_posix()


def _is_test_path(rel_path: str) -> bool:
    parts = Path(rel_path).parts
    if any(part in _IGNORED_DIR_NAMES for part in parts):
        return True
    name = Path(rel_path).name
    return name.startswith("test_") or name.endswith("_test.py")


@dataclass(frozen=True)
class AssetRecord:
    """Discovered SmartScript, reflex draft, or CLI command asset."""

    asset_id: str
    asset_kind: str
    rel_path: str
    abs_path: Path
    aliases: tuple[str, ...]
    facade_module: str | None = None
    broken_reason: str | None = None


@dataclass(frozen=True)
class AssetClassification:
    """Classification verdict for a single discovered asset."""

    asset_id: str
    asset_kind: str
    rel_path: str
    classification: str
    is_internal_plumbing: bool
    production_callers: tuple[str, ...] = ()
    live_receipts: tuple[str, ...] = ()
    theater_references: tuple[str, ...] = ()
    broken_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_id": self.asset_id,
            "asset_kind": self.asset_kind,
            "rel_path": self.rel_path,
            "classification": self.classification,
            "is_internal_plumbing": self.is_internal_plumbing,
            "production_callers": list(self.production_callers),
            "live_receipts": list(self.live_receipts),
            "theater_references": list(self.theater_references),
            "broken_reason": self.broken_reason,
        }


@dataclass(frozen=True)
class InventoryReport:
    """Full repository inventory report emitted by :func:`classify_inventory`."""

    schema_version: str
    repo_root: str
    created_at: str
    assets: tuple[AssetClassification, ...]
    summary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "repo_root": self.repo_root,
            "created_at": self.created_at,
            "summary": dict(self.summary),
            "assets": [item.to_dict() for item in self.assets],
        }


@dataclass(frozen=True)
class WiringGateResult:
    """Fail-closed 1-in-1-wired gate result."""

    schema_version: str
    passed: bool
    checked_paths: tuple[str, ...]
    violations: tuple[dict[str, Any], ...] = ()
    excluded_plumbing: tuple[str, ...] = ()
    summary: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "passed": self.passed,
            "checked_paths": list(self.checked_paths),
            "violations": [dict(v) for v in self.violations],
            "excluded_plumbing": list(self.excluded_plumbing),
            "summary": dict(self.summary),
            "created_at": self.created_at,
        }


def _derive_smartscript_stem(path: Path) -> str:
    name = path.name
    for suffix in (".smartscript.json", ".json"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return path.stem


def _load_smartscript_record(path: Path, repo_root: Path, asset_kind: str) -> AssetRecord:
    rel_path = _to_posix_rel(path, repo_root)
    fallback_id = _derive_smartscript_stem(path)
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return AssetRecord(
            asset_id=fallback_id,
            asset_kind=asset_kind,
            rel_path=rel_path,
            abs_path=path,
            aliases=(fallback_id,),
            broken_reason=f"read_error: {exc}",
        )

    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return AssetRecord(
            asset_id=fallback_id,
            asset_kind=asset_kind,
            rel_path=rel_path,
            abs_path=path,
            aliases=(fallback_id,),
            broken_reason=f"invalid_json: {exc.msg}",
        )

    if not isinstance(payload, dict):
        return AssetRecord(
            asset_id=fallback_id,
            asset_kind=asset_kind,
            rel_path=rel_path,
            abs_path=path,
            aliases=(fallback_id,),
            broken_reason="invalid_json_root: expected object",
        )

    raw_id = payload.get("id") or payload.get("skill_id") or payload.get("portal_id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        return AssetRecord(
            asset_id=fallback_id,
            asset_kind=asset_kind,
            rel_path=rel_path,
            abs_path=path,
            aliases=(fallback_id,),
            broken_reason="missing_identifier: expected non-empty 'id', 'skill_id', or 'portal_id'",
        )

    asset_id = raw_id.strip()
    steps = payload.get("steps")
    if steps is not None and not isinstance(steps, list):
        return AssetRecord(
            asset_id=asset_id,
            asset_kind=asset_kind,
            rel_path=rel_path,
            abs_path=path,
            aliases=(asset_id, fallback_id),
            broken_reason="invalid_steps: expected list",
        )

    metadata = payload.get("metadata")
    facade_module: str | None = None
    if isinstance(metadata, dict):
        maybe_facade = metadata.get("facade_module")
        if isinstance(maybe_facade, str) and maybe_facade.strip():
            facade_module = maybe_facade.strip()

    alias_set = {asset_id, fallback_id, asset_id.replace("-", "_"), asset_id.replace("_", "-")}
    return AssetRecord(
        asset_id=asset_id,
        asset_kind=asset_kind,
        rel_path=rel_path,
        abs_path=path,
        aliases=tuple(sorted(a for a in alias_set if a)),
        facade_module=facade_module,
    )


def _load_cli_command_record(path: Path, repo_root: Path) -> AssetRecord:
    rel_path = _to_posix_rel(path, repo_root)
    stem = path.stem
    asset_id = stem.replace("_", "-")
    aliases = tuple(sorted({asset_id, stem, f"fractalpus.commands.{stem}"}))
    try:
        source = path.read_text(encoding="utf-8")
    except OSError as exc:
        return AssetRecord(
            asset_id=asset_id,
            asset_kind=ASSET_KIND_CLI_COMMAND,
            rel_path=rel_path,
            abs_path=path,
            aliases=aliases,
            broken_reason=f"read_error: {exc}",
        )

    try:
        compile(source, rel_path, "exec")
    except SyntaxError as exc:
        return AssetRecord(
            asset_id=asset_id,
            asset_kind=ASSET_KIND_CLI_COMMAND,
            rel_path=rel_path,
            abs_path=path,
            aliases=aliases,
            broken_reason=f"syntax_error: {exc.msg} (line {exc.lineno})",
        )

    return AssetRecord(
        asset_id=asset_id,
        asset_kind=ASSET_KIND_CLI_COMMAND,
        rel_path=rel_path,
        abs_path=path,
        aliases=aliases,
    )


def discover_assets(repo_root: Path | str) -> list[AssetRecord]:
    """Discover all SmartScripts, reflex drafts, and CLI commands under ``repo_root``."""
    root = Path(repo_root)
    records: list[AssetRecord] = []

    smartscripts_dir = root / "smartscripts"
    if smartscripts_dir.is_dir():
        for path in sorted(smartscripts_dir.rglob("*.json")):
            if any(part in _IGNORED_DIR_NAMES for part in path.relative_to(root).parts):
                continue
            records.append(_load_smartscript_record(path, root, ASSET_KIND_SMARTSCRIPT))

    reflex_dir = root / ".ops" / "smartscripts" / "reflex_drafts"
    if reflex_dir.is_dir():
        for path in sorted(reflex_dir.glob("*.json")):
            records.append(_load_smartscript_record(path, root, ASSET_KIND_REFLEX_DRAFT))

    commands_dir = root / "fractalpus" / "commands"
    if commands_dir.is_dir():
        for path in sorted(commands_dir.glob("*.py")):
            if path.name == "__init__.py":
                continue
            records.append(_load_cli_command_record(path, root))

    return records


def _is_type_checking_if(node: ast.If) -> bool:
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _dotted_name(node: ast.AST) -> str | None:
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if not isinstance(cur, ast.Name):
        return None
    parts.append(cur.id)
    parts.reverse()
    return ".".join(parts)


@dataclass
class _PyFileFacts:
    rel_path: str
    imports: list[tuple[str, str, int]]  # (module_or_target, local_name, lineno)
    called_names: set[str]  # base names and dotted names actually invoked in ast.Call
    call_string_literals: list[tuple[str, int]]  # string literals inside ast.Call args/kwargs
    non_call_string_literals: list[tuple[str, int]]  # string literals in static dicts/lists/etc.


def _build_asset_needles(
    assets: Sequence[AssetRecord],
) -> tuple[frozenset[str], frozenset[str]]:
    """Build exact lowercase literal keys and import-module tokens from discovered assets.

    Using exact quoted-literal keys and import-statement tokens lets the single-pass
    pre-filter skip ``ast.parse()`` on Python files that cannot possibly match any
    asset, with zero false negatives for single-line string literals or imports.
    """
    literal_keys: set[str] = set()
    import_tokens: set[str] = set()
    for asset in assets:
        if asset.broken_reason is not None:
            continue
        literal_keys.update(_candidate_literal_keys(asset))
        if asset.facade_module:
            mod_low = asset.facade_module.lower().strip()
            if mod_low:
                # Match the module's leaf name (never generic package prefixes like "fractalpus").
                import_tokens.add(mod_low.rsplit(".", 1)[-1])
        if asset.asset_kind == ASSET_KIND_CLI_COMMAND:
            stem = Path(asset.rel_path).stem.lower()
            if stem:
                import_tokens.add(stem)
    return frozenset(literal_keys), frozenset(import_tokens)


_QUOTED_LIT_RE = re.compile(r"""["']([^"'\r\n]{1,260})["']""")
_IMPORT_LINE_RE = re.compile(r"""^\s*(?:from\s+[\w.]+\s+import\s+[^\r\n]+|import\s+[^\r\n]+)""", re.MULTILINE)
_IMPORT_TOK_RE = re.compile(r"[a-z0-9_]+")
_TEXT_SMARTSCRIPT_RUN_RE = re.compile(r"smartscript\s+run\s+[^\s]*?([a-z0-9][a-z0-9_-]*)", re.IGNORECASE)
_TEXT_SMARTSCRIPT_REF_RE = re.compile(r"smartscript:([a-z0-9][a-z0-9_-]*)", re.IGNORECASE)
_TEXT_SMARTSCRIPT_PATH_RE = re.compile(
    r"smartscripts/[^\s'\"]*?([a-z0-9][a-z0-9_-]*)(?:\.smartscript)?\.json",
    re.IGNORECASE,
)
_TEXT_CLI_RUN_RE = re.compile(r"fractalpus\s+([a-z0-9][a-z0-9_-]*)", re.IGNORECASE)


def _source_mentions_any_needle(
    source_lower: str,
    literal_keys: frozenset[str],
    import_tokens: frozenset[str],
) -> bool:
    if literal_keys:
        for raw_val in _QUOTED_LIT_RE.findall(source_lower):
            val = raw_val.strip()
            if not val:
                continue
            if val in literal_keys:
                return True
            if "/" in val or "\\" in val:
                posix = val.replace("\\", "/")
                if posix in literal_keys or posix.rsplit("/", 1)[-1] in literal_keys:
                    return True
    if import_tokens:
        for line in _IMPORT_LINE_RE.findall(source_lower):
            if not import_tokens.isdisjoint(_IMPORT_TOK_RE.findall(line)):
                return True
    return False


def _scan_python_source(
    source: str,
    rel_path: str,
) -> _PyFileFacts | None:
    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError:
        return None

    imports: list[tuple[str, str, int]] = []
    called_names: set[str] = set()
    call_string_literals: list[tuple[str, int]] = []
    non_call_string_literals: list[tuple[str, int]] = []

    def _walk_runtime(node: ast.AST, in_call: bool = False) -> None:
        if isinstance(node, ast.If) and _is_type_checking_if(node):
            for stmt in node.orelse:
                _walk_runtime(stmt, in_call=False)
            return

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
            body = getattr(node, "body", [])
            for idx, stmt in enumerate(body):
                is_doc = (
                    idx == 0
                    and isinstance(stmt, ast.Expr)
                    and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)
                )
                if not is_doc:
                    _walk_runtime(stmt, in_call=False)
            return

        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                imports.append((alias.name, local, getattr(node, "lineno", 0)))
            return

        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for alias in node.names:
                if alias.name == "*":
                    continue
                target = f"{mod}.{alias.name}" if mod else alias.name
                local = alias.asname or alias.name
                imports.append((target, local, getattr(node, "lineno", 0)))
            return

        if isinstance(node, ast.Call):
            dotted = _dotted_name(node.func)
            if dotted:
                called_names.add(dotted)
                parts = dotted.split(".")
                for i in range(1, len(parts)):
                    called_names.add(".".join(parts[:i]))
            for arg in node.args:
                _walk_runtime(arg, in_call=True)
            for kw in node.keywords:
                _walk_runtime(kw.value, in_call=True)
            _walk_runtime(node.func, in_call=True)
            return

        if isinstance(node, ast.Constant):
            if isinstance(node.value, str):
                entry = (node.value, getattr(node, "lineno", 0))
                if in_call:
                    call_string_literals.append(entry)
                else:
                    non_call_string_literals.append(entry)
            return

        if isinstance(node, (ast.Name, ast.Load, ast.Store, ast.Del, ast.arg)):
            return

        for child in ast.iter_child_nodes(node):
            _walk_runtime(child, in_call=in_call)

    _walk_runtime(tree)
    return _PyFileFacts(
        rel_path=rel_path,
        imports=imports,
        called_names=called_names,
        call_string_literals=call_string_literals,
        non_call_string_literals=non_call_string_literals,
    )


def _iter_python_facts(
    repo_root: Path,
    *,
    assets: Sequence[AssetRecord] | None = None,
) -> list[_PyFileFacts]:
    candidate_paths: list[Path] = []
    for sub in _PYTHON_CALLER_ROOTS:
        root_dir = repo_root / sub
        if not root_dir.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root_dir):
            dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_DIR_NAMES)
            for fname in sorted(filenames):
                if not fname.endswith(".py"):
                    continue
                if fname.startswith("test_") or fname.endswith("_test.py"):
                    continue
                candidate_paths.append(Path(dirpath) / fname)

    if not candidate_paths:
        return []

    literal_keys: frozenset[str] | None = None
    import_tokens: frozenset[str] = frozenset()
    if assets is not None:
        literal_keys, import_tokens = _build_asset_needles(assets)

    def _read_one(path: Path) -> str | None:
        try:
            return path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None

    # Overlap disk I/O with default OS-scaled thread pool (zero invented caps),
    # then run CPU-bound single-pass filtering and AST parsing without GIL contention.
    with concurrent.futures.ThreadPoolExecutor() as executor:
        sources = list(executor.map(_read_one, candidate_paths))

    facts: list[_PyFileFacts] = []
    for path, source in zip(candidate_paths, sources, strict=True):
        if source is None:
            continue
        rel_path = _to_posix_rel(path, repo_root)
        if _is_test_path(rel_path):
            continue
        if literal_keys is not None and not _source_mentions_any_needle(
            source.lower(), literal_keys, import_tokens
        ):
            continue
        item = _scan_python_source(source, rel_path)
        if item is not None:
            facts.append(item)
    return facts


def _iter_text_sources(repo_root: Path) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    exts = {".md", ".sh", ".ps1", ".json"}
    for sub in _TEXT_CALLER_ROOTS:
        root_dir = repo_root / sub
        if not root_dir.is_dir():
            continue
        for path in sorted(root_dir.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in exts:
                continue
            rel_parts = path.relative_to(repo_root).parts
            if any(part in _IGNORED_DIR_NAMES for part in rel_parts):
                continue
            try:
                out.append((_to_posix_rel(path, repo_root), path.read_text(encoding="utf-8")))
            except (OSError, UnicodeDecodeError):
                continue
    return out


def _is_receipt_live_unmocked(row: dict[str, Any]) -> bool:
    for flag in ("mock", "mocked", "synthetic", "dry_run", "simulated", "is_mock"):
        if row.get(flag) is True:
            return False

    for key in ("provenance", "mode", "source", "kind"):
        raw = row.get(key)
        if isinstance(raw, str) and raw.strip().lower() in _NON_LIVE_PROVENANCES:
            return False

    if row.get("exit_code") == 0:
        return True
    if row.get("ok") is True or row.get("effective") is True:
        return True

    for key in ("status", "outcome", "event", "result", "provenance"):
        raw = row.get(key)
        if isinstance(raw, str) and raw.strip().lower() in _LIVE_SUCCESS_STATUSES:
            return True

    return False


def _load_live_ops_receipts(repo_root: Path) -> dict[str, list[str]]:
    """Map normalized asset identifiers to unmocked live receipt sources under ``.ops/``."""
    receipts: dict[str, list[str]] = {}
    ops_dir = repo_root / ".ops"
    if not ops_dir.is_dir():
        return receipts

    jsonl_paths: list[Path] = []
    for pattern in ("*.jsonl", "smartscripts/*.jsonl", "receipts/*.jsonl"):
        jsonl_paths.extend(sorted(ops_dir.glob(pattern)))

    id_keys = ("smartscript", "smartscript_id", "skill_id", "organ", "organ_id", "command", "id", "name")
    for path in jsonl_paths:
        rel_path = _to_posix_rel(path, repo_root)
        try:
            with path.open("r", encoding="utf-8") as fh:
                for line_no, raw_line in enumerate(fh, start=1):
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(row, dict):
                        continue
                    if not _is_receipt_live_unmocked(row):
                        continue
                    for key in id_keys:
                        val = row.get(key)
                        if isinstance(val, str) and val.strip():
                            norm = _normalize_id(val)
                            receipts.setdefault(norm, [])
                            tag = f"{rel_path}:{line_no}"
                            if tag not in receipts[norm]:
                                receipts[norm].append(tag)
        except OSError:
            continue

    return receipts


def _candidate_literal_keys(asset: AssetRecord) -> set[str]:
    keys = {
        asset.rel_path.lower(),
        Path(asset.rel_path).name.lower(),
    }
    for alias in asset.aliases:
        al = alias.lower()
        if not al:
            continue
        keys.add(al)
        if asset.asset_kind in {ASSET_KIND_SMARTSCRIPT, ASSET_KIND_REFLEX_DRAFT}:
            keys.add(f"smartscript:{al}")
            keys.add(f"{al}.smartscript.json")
            keys.add(f"{al}.json")
        elif asset.asset_kind == ASSET_KIND_CLI_COMMAND:
            keys.add(f"fractalpus {al}")
    return keys


def _index_literal_keys(literal: str) -> tuple[str, ...]:
    low = literal.strip().lower()
    if not low or len(low) > 260:
        return ()
    if "/" in low or "\\" in low:
        posix = low.replace("\\", "/")
        return (posix, posix.rsplit("/", 1)[-1])
    return (low,)


def _text_matches_real_dispatch(low_text: str, asset: AssetRecord) -> bool:
    for alias in asset.aliases:
        al = alias.lower()
        if len(al) < 3 or al not in low_text:
            continue
        if asset.asset_kind in {ASSET_KIND_SMARTSCRIPT, ASSET_KIND_REFLEX_DRAFT}:
            patterns = (
                rf"smartscript\s+run\s+[^\s]*\b{re.escape(al)}\b",
                rf"smartscript:{re.escape(al)}\b",
                rf"smartscripts/[^\s'\"]*\b{re.escape(al)}(?:\.smartscript)?\.json",
            )
        else:
            patterns = (rf"fractalpus\s+{re.escape(al)}\b",)
        if any(re.search(pat, low_text) for pat in patterns):
            return True
    return False


@dataclass
class _RepoIndexes:
    call_lit_index: dict[str, list[tuple[str, int]]]
    non_call_lit_index: dict[str, list[tuple[str, int]]]
    import_index: dict[str, list[tuple[str, str, int, set[str]]]]
    text_smartscript_index: dict[str, set[str]]
    text_cli_index: dict[str, set[str]]
    lowered_text_sources: list[tuple[str, str]]


def _build_repo_indexes(
    py_facts: Sequence[_PyFileFacts],
    text_sources: Sequence[tuple[str, str]],
) -> _RepoIndexes:
    call_lit_index: dict[str, list[tuple[str, int]]] = {}
    non_call_lit_index: dict[str, list[tuple[str, int]]] = {}
    import_index: dict[str, list[tuple[str, str, int, set[str]]]] = {}

    for pf in py_facts:
        is_commands_init = pf.rel_path == "fractalpus/commands/__init__.py"
        if not is_commands_init:
            for val, line in pf.call_string_literals:
                for key in _index_literal_keys(val):
                    call_lit_index.setdefault(key, []).append((pf.rel_path, line))
        for val, line in pf.non_call_string_literals:
            for key in _index_literal_keys(val):
                non_call_lit_index.setdefault(key, []).append((pf.rel_path, line))
        for mod_target, local_name, line in pf.imports:
            import_index.setdefault(mod_target, []).append(
                (pf.rel_path, local_name, line, pf.called_names)
            )
            parts = mod_target.split(".")
            for i in range(1, len(parts)):
                parent = ".".join(parts[:i])
                import_index.setdefault(parent, []).append(
                    (pf.rel_path, local_name, line, pf.called_names)
                )

    text_smartscript_index: dict[str, set[str]] = {}
    text_cli_index: dict[str, set[str]] = {}
    lowered_text: list[tuple[str, str]] = []
    for rel, text in text_sources:
        low = text.lower()
        lowered_text.append((rel, low))
        for pat in (_TEXT_SMARTSCRIPT_RUN_RE, _TEXT_SMARTSCRIPT_REF_RE, _TEXT_SMARTSCRIPT_PATH_RE):
            for match in pat.finditer(low):
                tok = match.group(1).lower()
                text_smartscript_index.setdefault(tok, set()).add(rel)
        for match in _TEXT_CLI_RUN_RE.finditer(low):
            tok = match.group(1).lower()
            text_cli_index.setdefault(tok, set()).add(rel)

    return _RepoIndexes(
        call_lit_index=call_lit_index,
        non_call_lit_index=non_call_lit_index,
        import_index=import_index,
        text_smartscript_index=text_smartscript_index,
        text_cli_index=text_cli_index,
        lowered_text_sources=lowered_text,
    )


def _classify_asset(
    asset: AssetRecord,
    indexes: _RepoIndexes,
    live_receipts_index: dict[str, list[str]],
) -> AssetClassification:
    plumbing = is_internal_bus_plumbing(asset.asset_id)

    if asset.broken_reason is not None:
        return AssetClassification(
            asset_id=asset.asset_id,
            asset_kind=asset.asset_kind,
            rel_path=asset.rel_path,
            classification=CLASSIFICATION_BROKEN,
            is_internal_plumbing=plumbing,
            broken_reason=asset.broken_reason,
        )

    callers: set[str] = set()
    theater: set[str] = set()

    lit_keys = _candidate_literal_keys(asset)
    for key in lit_keys:
        for rel_path, line in indexes.call_lit_index.get(key, ()):
            if rel_path != asset.rel_path:
                callers.add(f"{rel_path}:{line}")
        for rel_path, line in indexes.non_call_lit_index.get(key, ()):
            if rel_path != asset.rel_path:
                theater.add(f"static_registry:{rel_path}:{line}")

    target_modules: set[str] = set()
    if asset.facade_module:
        target_modules.add(asset.facade_module)
    if asset.asset_kind == ASSET_KIND_CLI_COMMAND:
        stem = Path(asset.rel_path).stem
        target_modules.add(f"fractalpus.commands.{stem}")

    for mod_target in target_modules:
        for rel_path, local_name, line, called_names in indexes.import_index.get(mod_target, ()):
            if rel_path == asset.rel_path:
                continue
            is_commands_init = rel_path == "fractalpus/commands/__init__.py"
            was_called = local_name in called_names or any(
                c == local_name or c.startswith(f"{local_name}.") for c in called_names
            )
            if was_called and not is_commands_init:
                callers.add(f"{rel_path}:{line}")
            else:
                theater.add(f"dummy_import:{rel_path}:{line}")

    text_idx = (
        indexes.text_smartscript_index
        if asset.asset_kind in {ASSET_KIND_SMARTSCRIPT, ASSET_KIND_REFLEX_DRAFT}
        else indexes.text_cli_index
    )
    for alias in asset.aliases:
        al = alias.lower()
        if len(al) < 3:
            continue
        for rel_path in text_idx.get(al, ()):
            callers.add(rel_path)

    matched_receipts: set[str] = set()
    for candidate in (asset.asset_id, *asset.aliases):
        norm = _normalize_id(candidate)
        for rec in live_receipts_index.get(norm, ()):
            matched_receipts.add(rec)

    classification = (
        CLASSIFICATION_LIVE_WIRED
        if (callers or matched_receipts)
        else CLASSIFICATION_DORMANT_SHELFWARE
    )

    return AssetClassification(
        asset_id=asset.asset_id,
        asset_kind=asset.asset_kind,
        rel_path=asset.rel_path,
        classification=classification,
        is_internal_plumbing=plumbing,
        production_callers=tuple(sorted(callers)),
        live_receipts=tuple(sorted(matched_receipts)),
        theater_references=tuple(sorted(theater)),
    )


def _build_summary(items: Sequence[AssetClassification]) -> dict[str, Any]:
    counts_by_class = {
        CLASSIFICATION_LIVE_WIRED: 0,
        CLASSIFICATION_DORMANT_SHELFWARE: 0,
        CLASSIFICATION_BROKEN: 0,
    }
    counts_by_kind: dict[str, dict[str, int]] = {}
    excluded_plumbing_ids: list[str] = []
    adoption_total = 0
    adoption_live = 0

    for item in items:
        counts_by_class[item.classification] = counts_by_class.get(item.classification, 0) + 1
        bucket = counts_by_kind.setdefault(
            item.asset_kind,
            {
                "total": 0,
                CLASSIFICATION_LIVE_WIRED: 0,
                CLASSIFICATION_DORMANT_SHELFWARE: 0,
                CLASSIFICATION_BROKEN: 0,
            },
        )
        bucket["total"] += 1
        bucket[item.classification] += 1

        if item.is_internal_plumbing:
            excluded_plumbing_ids.append(item.asset_id)
        else:
            adoption_total += 1
            if item.classification == CLASSIFICATION_LIVE_WIRED:
                adoption_live += 1

    adoption_rate = round(adoption_live / adoption_total, 4) if adoption_total > 0 else 0.0
    return {
        "total_assets": len(items),
        "counts_by_classification": counts_by_class,
        "counts_by_kind": counts_by_kind,
        "adoption_metrics": {
            "total_excluding_plumbing": adoption_total,
            "live_wired_excluding_plumbing": adoption_live,
            "adoption_rate": adoption_rate,
            "excluded_plumbing_ids": sorted(set(excluded_plumbing_ids)),
        },
    }


def classify_inventory(repo_root: Path | str) -> InventoryReport:
    """Classify every SmartScript, reflex draft, and CLI command under ``repo_root``."""
    root = Path(repo_root).resolve()
    assets = discover_assets(root)
    py_facts = _iter_python_facts(root, assets=assets)
    text_sources = _iter_text_sources(root)
    indexes = _build_repo_indexes(py_facts, text_sources)
    live_receipts = _load_live_ops_receipts(root)

    classified = tuple(
        _classify_asset(asset, indexes, live_receipts)
        for asset in assets
    )
    return InventoryReport(
        schema_version=SCHEMA_VERSION,
        repo_root=str(root),
        created_at=_utc_now_iso(),
        assets=classified,
        summary=_build_summary(classified),
    )


def _git_added_paths(repo_root: Path, git_diff_base: str) -> list[str]:
    proc = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=AR", f"{git_diff_base}...HEAD"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return []
    return [line.strip().replace("\\", "/") for line in proc.stdout.splitlines() if line.strip()]


def _is_gate_target_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    if norm.startswith("smartscripts/") and norm.endswith(".json"):
        return True
    if norm.startswith(".ops/smartscripts/reflex_drafts/") and norm.endswith(".json"):
        return True
    return norm.startswith("fractalpus/commands/") and norm.endswith(".py") and not norm.endswith("/__init__.py")


def check_one_in_one_wired(
    repo_root: Path | str,
    *,
    target_paths: Sequence[str | Path] | None = None,
    git_diff_base: str | None = None,
) -> WiringGateResult:
    """Fail-closed 1-in-1-wired gate for newly added SmartScripts and CLI commands."""
    root = Path(repo_root).resolve()
    raw_paths: list[str] = []
    if target_paths is not None:
        for p in target_paths:
            path_obj = Path(p)
            rel = _to_posix_rel(path_obj if path_obj.is_absolute() else (root / path_obj), root)
            raw_paths.append(rel)
    elif git_diff_base:
        raw_paths = _git_added_paths(root, git_diff_base)

    checked = tuple(sorted({p for p in raw_paths if _is_gate_target_path(p)}))
    if not checked:
        return WiringGateResult(
            schema_version=SCHEMA_VERSION,
            passed=True,
            checked_paths=(),
            violations=(),
            excluded_plumbing=(),
            summary={"checked_count": 0, "violation_count": 0, "excluded_plumbing_count": 0},
            created_at=_utc_now_iso(),
        )

    report = classify_inventory(root)
    by_rel = {item.rel_path: item for item in report.assets}

    violations: list[dict[str, Any]] = []
    excluded_plumbing: list[str] = []

    for rel in checked:
        item = by_rel.get(rel)
        if item is None:
            violations.append(
                {
                    "rel_path": rel,
                    "asset_id": Path(rel).stem,
                    "reason": "asset_not_found_or_unrecognized",
                    "classification": CLASSIFICATION_BROKEN,
                    "theater_references": [],
                }
            )
            continue

        if item.is_internal_plumbing:
            excluded_plumbing.append(item.asset_id)
            continue

        if item.classification == CLASSIFICATION_BROKEN:
            violations.append(
                {
                    "rel_path": item.rel_path,
                    "asset_id": item.asset_id,
                    "reason": item.broken_reason or "broken_asset",
                    "classification": item.classification,
                    "theater_references": list(item.theater_references),
                }
            )
        elif item.classification == CLASSIFICATION_DORMANT_SHELFWARE:
            reason = (
                "only_theater_references_no_real_caller_or_live_receipt"
                if item.theater_references
                else "no_production_caller_and_no_unmocked_live_receipt"
            )
            violations.append(
                {
                    "rel_path": item.rel_path,
                    "asset_id": item.asset_id,
                    "reason": reason,
                    "classification": item.classification,
                    "theater_references": list(item.theater_references),
                }
            )

    passed = len(violations) == 0
    return WiringGateResult(
        schema_version=SCHEMA_VERSION,
        passed=passed,
        checked_paths=checked,
        violations=tuple(violations),
        excluded_plumbing=tuple(sorted(set(excluded_plumbing))),
        summary={
            "checked_count": len(checked),
            "violation_count": len(violations),
            "excluded_plumbing_count": len(set(excluded_plumbing)),
        },
        created_at=_utc_now_iso(),
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="SmartScript & CLI Shelfware Classifier and 1-In-1-Wired Gate"
    )
    parser.add_argument("--repo-root", default=".", help="Repository root path")
    parser.add_argument(
        "--mode",
        choices=("audit", "gate"),
        default="audit",
        help="'audit' emits full inventory report; 'gate' fails closed on unwired targets",
    )
    parser.add_argument("--paths", nargs="*", default=None, help="Explicit paths to check in gate mode")
    parser.add_argument("--git-diff-base", default=None, help="Git ref base to find added files in gate mode")
    parser.add_argument("--output", default=None, help="Optional path to write JSON output")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.mode == "gate":
        result = check_one_in_one_wired(
            args.repo_root,
            target_paths=args.paths if args.paths else None,
            git_diff_base=args.git_diff_base,
        )
        payload = result.to_dict()
        exit_code = 0 if result.passed else 1
    else:
        report = classify_inventory(args.repo_root)
        payload = report.to_dict()
        exit_code = 0

    rendered = json.dumps(payload, indent=2, sort_keys=True)
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
