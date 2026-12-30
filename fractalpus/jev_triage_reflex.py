"""Sub-200ms Jev System-1 pre-PR triage & read-only cognitive-trace mining reflex.

Pure Python 3.10+ standard library module with zero third-party dependencies.
Provides:
  - Fast diff and PR context collection (committed + working-tree + untracked, or explicit files).
  - Four deterministic static pre-PR detectors (MISSING_ISSUE_CLOSE, TEST_COVERAGE_GAP,
    SYS_PATH_MUTATION, BORAX_UNWIRED_OR_STUB).
  - $0-token fast-path for trivial doc/non-code changes.
  - Compact (<1500B) batched Jev System-1 `ask_pack` risk triage with hash-chained receipt checks.
  - Strictly read-only `cognitive_traces.jsonl` SmartScript candidate mining.
"""

from __future__ import annotations

import argparse
import ast
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any

SCHEMA_VERSION = "1.0"
DEFAULT_MODEL = "jev-1.16.0"
MAX_STATE_PAYLOAD_BYTES = 1500
DEFAULT_TRACES_PATH = Path(".ops") / "cognitive_traces.jsonl"
DEFAULT_RECEIPTS_PATH = Path(".ops") / "jev_receipts.jsonl"
ISSUE_CLOSE_RE = re.compile(
    r"(?i)\b(?:closes?|fix(?:es|ed)?|resolve(?:s|d)?)\s+(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#\d+\b"
)

_RISK_TIERS: tuple[str, ...] = ("low", "medium", "high", "critical")
_RISK_ORDER: dict[str, int] = {tier: idx for idx, tier in enumerate(_RISK_TIERS)}
_FORBIDDEN_SYS_PATH_METHODS: frozenset[str] = frozenset({"insert", "append"})
_STUB_MARKERS: frozenset[str] = frozenset(
    {"stub", "placeholder", "mock", "not_implemented", "todo"}
)
_EXCLUDED_PROD_STEMS: frozenset[str] = frozenset({"__init__", "__main__"})
_EXCLUDED_UNWIRED_STEMS: frozenset[str] = frozenset({"__init__", "__main__", "cli"})
_DOC_EXTENSIONS: frozenset[str] = frozenset(
    {".md", ".markdown", ".txt", ".rst", ".adoc", ".license", ".gitignore"}
)
_NON_CODE_EXTENSIONS: frozenset[str] = _DOC_EXTENSIONS | frozenset(
    {".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".csv"}
)
_CORE_SUBSYSTEMS: frozenset[str] = frozenset(
    {"fractalpus", "crates", "hooks", "scripts"}
)
_DYNAMIC_LOADER_NAMES: frozenset[str] = frozenset(
    {
        "load_plugin_script",
        "import_module",
        "_load_script_module",
        "_dispatch_script_main",
        "_import_fractalpus_module",
    }
)
_MAX_MINED_CANDIDATES = 20

_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_WIN_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s\"'`,;)]+")
_POSIX_PATH_RE = re.compile(r"(?:(?<=^)|(?<=[\s=\"'`,(]))/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]*")
_REL_PATH_RE = re.compile(r"(?:(?<=^)|(?<=[\s=\"'`,(]))\.\.?/[^\s\"'`,;)]+")
_SHA_RE = re.compile(r"\b(?=[0-9a-fA-F]*[0-9])[0-9a-fA-F]{7,64}\b")
_ISSUE_NUM_RE = re.compile(r"#\d+\b")
_NUM_RE = re.compile(r"\b\d+\b")
_WS_RE = re.compile(r"\s+")
_SLUG_RE = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True)
class TriageFinding:
    code: str
    severity: str
    path: str
    line: int
    message: str
    remediation: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "path": self.path,
            "line": int(self.line),
            "message": self.message,
            "remediation": self.remediation,
        }


@dataclass(frozen=True)
class SmartScriptCandidate:
    candidate_id: str
    sequence: tuple[str, ...]
    occurrences: int
    estimated_token_savings: int
    suggested_name: str
    advisory_only: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "sequence": list(self.sequence),
            "occurrences": int(self.occurrences),
            "estimated_token_savings": int(self.estimated_token_savings),
            "suggested_name": self.suggested_name,
            "advisory_only": bool(self.advisory_only),
        }


@dataclass(frozen=True)
class JevTriageReport:
    schema_version: str
    verdict: str
    risk_tier: str
    fast_path_used: bool
    jev_called: bool
    live_verified: bool
    jev_status: str
    jev_model: str
    jev_latency_ms: int | None
    decision_latency_ms: int | None
    total_latency_ms: float
    merge_ready_prob: float | None
    risk_probabilities: dict[str, float] | None
    call_id: str | None
    input_sha256: str | None
    response_sha256: str | None
    ledger_sha256: str | None
    receipt_verified: bool
    receipts_path: str | None
    changed_files: tuple[str, ...]
    diff_stats: dict[str, Any]
    findings: tuple[TriageFinding, ...]
    smartscript_candidates: tuple[SmartScriptCandidate, ...]
    markdown_summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "verdict": self.verdict,
            "risk_tier": self.risk_tier,
            "fast_path_used": bool(self.fast_path_used),
            "jev_called": bool(self.jev_called),
            "live_verified": bool(self.live_verified),
            "jev_status": self.jev_status,
            "jev_model": self.jev_model,
            "jev_latency_ms": self.jev_latency_ms,
            "decision_latency_ms": self.decision_latency_ms,
            "total_latency_ms": round(float(self.total_latency_ms), 3),
            "merge_ready_prob": self.merge_ready_prob,
            "risk_probabilities": (
                dict(self.risk_probabilities)
                if self.risk_probabilities is not None
                else None
            ),
            "call_id": self.call_id,
            "input_sha256": self.input_sha256,
            "response_sha256": self.response_sha256,
            "ledger_sha256": self.ledger_sha256,
            "receipt_verified": bool(self.receipt_verified),
            "receipts_path": self.receipts_path,
            "changed_files": list(self.changed_files),
            "diff_stats": dict(self.diff_stats),
            "findings": [f.to_dict() for f in self.findings],
            "smartscript_candidates": [c.to_dict() for c in self.smartscript_candidates],
            "markdown_summary": self.markdown_summary,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, ensure_ascii=False)


def _normalize_rel_posix(repo_root: Path, raw_path: str | Path) -> str:
    text = str(raw_path).strip().replace("\\", "/")
    if not text:
        return ""
    candidate = Path(text)
    if candidate.is_absolute():
        try:
            return candidate.resolve().relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            return candidate.as_posix()
    while text.startswith("./"):
        text = text[2:]
    return text


def _count_file_lines(path: Path) -> int:
    try:
        if not path.is_file():
            return 0
        data = path.read_bytes()
    except OSError:
        return 0
    if not data:
        return 0
    return data.count(b"\n") + (0 if data.endswith(b"\n") else 1)


def _run_git(repo_root: Path, args: Sequence[str], *, timeout_s: float = 5.0) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _parse_numstat(output: str | None) -> dict[str, tuple[int, int]]:
    stats: dict[str, tuple[int, int]] = {}
    if not output:
        return stats
    for line in output.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        raw_add, raw_rem, raw_path = parts[0].strip(), parts[1].strip(), parts[2].strip()
        if "=>" in raw_path:
            # Handle rename notation like "dir/{old => new}" or "old => new".
            if "{" in raw_path and "}" in raw_path:
                prefix, rest = raw_path.split("{", 1)
                mid, suffix = rest.split("}", 1)
                _, new_part = mid.split("=>", 1)
                raw_path = f"{prefix}{new_part.strip()}{suffix}"
            else:
                _, new_part = raw_path.split("=>", 1)
                raw_path = new_part.strip()
        rel = raw_path.replace("\\", "/").lstrip("./")
        if not rel:
            continue
        added = int(raw_add) if raw_add.isdigit() else 0
        removed = int(raw_rem) if raw_rem.isdigit() else 0
        prev_add, prev_rem = stats.get(rel, (0, 0))
        if (added + removed) >= (prev_add + prev_rem):
            stats[rel] = (added, removed)
    return stats


def _is_test_py_file(rel_posix: str) -> bool:
    norm = rel_posix.replace("\\", "/")
    parts = norm.split("/")
    name = parts[-1]
    return (
        len(parts) >= 2
        and parts[0] == "tests"
        and name.startswith("test_")
        and name.endswith(".py")
    )


def _is_prod_py_file(rel_posix: str) -> bool:
    norm = rel_posix.replace("\\", "/")
    if not norm.endswith(".py"):
        return False
    parts = norm.split("/")
    name = parts[-1]
    stem = Path(name).stem
    if stem in _EXCLUDED_PROD_STEMS:
        return False
    if "tests" in parts or "test" in parts or name.startswith("test_") or name.endswith("_test.py"):
        return False
    if parts[0] == "fractalpus" and len(parts) >= 2:
        return True
    if parts[0] == "scripts" and len(parts) == 2:
        return True
    return False


def _extension_key(rel_posix: str) -> str:
    name = rel_posix.rsplit("/", 1)[-1]
    if name.lower() == ".gitignore":
        return ".gitignore"
    if name.upper() == "LICENSE":
        return ".license"
    return Path(name).suffix.lower() or "<none>"


def _subsystem_key(rel_posix: str) -> str:
    return rel_posix.split("/", 1)[0] if "/" in rel_posix else "root"


def _read_pr_body_text(
    repo_root: Path,
    pr_body: str,
    pr_body_file: str | Path | None,
) -> str:
    chunks: list[str] = []
    if pr_body and pr_body.strip():
        chunks.append(pr_body.strip())
    if pr_body_file is not None:
        raw_p = Path(pr_body_file)
        candidates = [raw_p] if raw_p.is_absolute() else [raw_p, repo_root / raw_p]
        for candidate in candidates:
            try:
                if candidate.is_file():
                    text = candidate.read_text(encoding="utf-8", errors="replace").strip()
                    if text:
                        chunks.append(text)
                    break
            except OSError:
                continue
    return "\n\n".join(chunks)


def build_compact_jev_state(
    diff_ctx: Mapping[str, Any],
    findings: Sequence[TriageFinding],
) -> dict[str, Any]:
    """Build a compact JSON-serializable state dict strictly under MAX_STATE_PAYLOAD_BYTES."""
    files = [str(f) for f in diff_ctx.get("changed_files", ())]
    subsystems = [str(s) for s in diff_ctx.get("subsystems", ())]
    finding_codes = sorted({f.code for f in findings})

    state: dict[str, Any] = {
        "files": list(files),
        "files_total": len(files),
        "added": int(diff_ctx.get("lines_added", 0)),
        "removed": int(diff_ctx.get("lines_removed", 0)),
        "subsystems": list(subsystems),
        "finding_codes": finding_codes,
        "has_tests": bool(diff_ctx.get("has_tests", False)),
        "has_issue_close": bool(diff_ctx.get("has_issue_close", False)),
    }

    def _byte_len(obj: Mapping[str, Any]) -> int:
        return len(json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))

    if _byte_len(state) < MAX_STATE_PAYLOAD_BYTES:
        return state

    # Progressively truncate file entries first (preserving files_total).
    while state["files"] and _byte_len(state) >= MAX_STATE_PAYLOAD_BYTES:
        state["files"].pop()

    # Cap individual long paths if even a single file list was empty? Wait - now check subsystems/codes.
    if _byte_len(state) >= MAX_STATE_PAYLOAD_BYTES and state["subsystems"]:
        state["subsystems"] = state["subsystems"][:8]
        while state["subsystems"] and _byte_len(state) >= MAX_STATE_PAYLOAD_BYTES:
            state["subsystems"].pop()

    if _byte_len(state) >= MAX_STATE_PAYLOAD_BYTES and state["finding_codes"]:
        while state["finding_codes"] and _byte_len(state) >= MAX_STATE_PAYLOAD_BYTES:
            state["finding_codes"].pop()

    return state


def collect_diff_context(
    repo_root: str | Path,
    *,
    base: str = "origin/main",
    head: str = "HEAD",
    files: Sequence[str | Path] | None = None,
    pr_body: str = "",
    pr_body_file: str | Path | None = None,
) -> dict[str, Any]:
    """Collect changed files, line counts, extensions, subsystems, and PR/commit text."""
    root = Path(repo_root).resolve()
    per_file: dict[str, tuple[int, int]] = {}
    new_files: set[str] = set()
    commit_messages = ""

    if files is not None:
        for raw in files:
            rel = _normalize_rel_posix(root, raw)
            if not rel:
                continue
            full_path = root / rel
            line_count = _count_file_lines(full_path)
            per_file[rel] = (line_count, 0)
    else:
        # 1) Committed diff against base (prefer merge-base triple-dot).
        committed_out = _run_git(root, ["diff", "--numstat", f"{base}...{head}"])
        if committed_out is None:
            committed_out = _run_git(root, ["diff", "--numstat", f"{base}..{head}"])
        for rel, pair in _parse_numstat(committed_out).items():
            per_file[rel] = pair

        # 2) Uncommitted working-tree changes against base (or HEAD/--cached fallback).
        wt_out = _run_git(root, ["diff", "--numstat", base])
        if wt_out is not None:
            for rel, pair in _parse_numstat(wt_out).items():
                prev = per_file.get(rel, (0, 0))
                if (pair[0] + pair[1]) >= (prev[0] + prev[1]):
                    per_file[rel] = pair
        else:
            for fallback_args in (
                ["diff", "--numstat", "HEAD"],
                ["diff", "--numstat", "--cached"],
                ["diff", "--numstat"],
            ):
                fb_out = _run_git(root, fallback_args)
                for rel, pair in _parse_numstat(fb_out).items():
                    prev = per_file.get(rel, (0, 0))
                    if (pair[0] + pair[1]) >= (prev[0] + prev[1]):
                        per_file[rel] = pair

        # 3) Untracked non-ignored files.
        untracked_out = _run_git(root, ["ls-files", "--others", "--exclude-standard"])
        if untracked_out:
            for line in untracked_out.splitlines():
                rel = line.strip().replace("\\", "/").lstrip("./")
                if not rel:
                    continue
                new_files.add(rel)
                if rel not in per_file:
                    per_file[rel] = (_count_file_lines(root / rel), 0)

        # 4) Added (A-status) files from git diff.
        added_committed = _run_git(root, ["diff", "--name-only", "--diff-filter=A", f"{base}...{head}"])
        if added_committed is None:
            added_committed = _run_git(root, ["diff", "--name-only", "--diff-filter=A", f"{base}..{head}"])
        added_wt = _run_git(root, ["diff", "--name-only", "--diff-filter=A", base])
        if added_wt is None:
            added_wt = _run_git(root, ["diff", "--name-only", "--diff-filter=A", "--cached"])
        for out in (added_committed, added_wt):
            if not out:
                continue
            for line in out.splitlines():
                rel = line.strip().replace("\\", "/").lstrip("./")
                if rel:
                    new_files.add(rel)

        # 5) Commit messages in base..head.
        log_out = _run_git(root, ["log", "--format=%B", f"{base}..{head}"])
        if log_out:
            commit_messages = log_out.strip()

    changed_files = sorted(per_file.keys())
    lines_added = sum(per_file[f][0] for f in changed_files)
    lines_removed = sum(per_file[f][1] for f in changed_files)

    ext_counter: Counter[str] = Counter(_extension_key(f) for f in changed_files)
    extensions = dict(sorted(ext_counter.items()))
    subsystems = sorted({_subsystem_key(f) for f in changed_files})

    pr_body_text = _read_pr_body_text(root, pr_body, pr_body_file)
    combined_parts = [p for p in (pr_body_text, commit_messages) if p]
    combined_text = "\n\n".join(combined_parts)
    has_issue_close = bool(ISSUE_CLOSE_RE.search(combined_text))
    has_tests = any(_is_test_py_file(f) for f in changed_files)

    ctx: dict[str, Any] = {
        "changed_files": changed_files,
        "lines_added": lines_added,
        "lines_removed": lines_removed,
        "extensions": extensions,
        "subsystems": subsystems,
        "new_files": sorted(new_files),
        "combined_text": combined_text,
        "has_issue_close": has_issue_close,
        "has_tests": has_tests,
        "payload_bytes": 0,
    }
    compact_state = build_compact_jev_state(ctx, ())
    ctx["payload_bytes"] = len(
        json.dumps(compact_state, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    )
    return ctx


def _parse_python_file(path: Path) -> ast.Module | None:
    try:
        if not path.is_file():
            return None
        source = path.read_text(encoding="utf-8", errors="replace")
        return ast.parse(source, filename=str(path))
    except (OSError, SyntaxError, ValueError):
        return None


def _is_protocol_class(node: ast.ClassDef) -> bool:
    for base in node.bases:
        if isinstance(base, ast.Name) and base.id == "Protocol":
            return True
        if isinstance(base, ast.Attribute) and base.attr == "Protocol":
            return True
    return False


def _has_abstract_or_overload_decorator(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in node.decorator_list:
        name = ""
        if isinstance(dec, ast.Name):
            name = dec.id
        elif isinstance(dec, ast.Attribute):
            name = dec.attr
        if name in {"abstractmethod", "overload"}:
            return True
    return False


def _dict_marker_hit(node: ast.Dict) -> str | None:
    for k, v in zip(node.keys, node.values):
        if isinstance(k, ast.Constant) and isinstance(k.value, str):
            if k.value.lower() in _STUB_MARKERS:
                return f'"{k.value}"'
        if isinstance(v, ast.Constant) and isinstance(v.value, str):
            vl = v.value.lower()
            if vl in _STUB_MARKERS or any(
                m in vl for m in ("not_implemented", "placeholder")
            ):
                return f'"{v.value}"'
    return None


def _detect_sys_path_mutations(repo_root: Path, changed_files: Sequence[str]) -> list[TriageFinding]:
    findings: list[TriageFinding] = []
    for rel in changed_files:
        norm = rel.replace("\\", "/")
        if not norm.endswith(".py"):
            continue
        top = norm.split("/", 1)[0]
        if top not in {"scripts", "hooks"}:
            continue
        tree = _parse_python_file(repo_root / norm)
        if tree is None:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr in _FORBIDDEN_SYS_PATH_METHODS
                and isinstance(func.value, ast.Attribute)
                and func.value.attr == "path"
                and isinstance(func.value.value, ast.Name)
                and func.value.value.id == "sys"
            ):
                findings.append(
                    TriageFinding(
                        code="SYS_PATH_MUTATION",
                        severity="BLOCK",
                        path=norm,
                        line=int(getattr(node, "lineno", 1)),
                        message=f"Forbidden `sys.path.{func.attr}(...)` mutation in `{norm}`.",
                        remediation="Use package imports or importlib.util.spec_from_file_location instead of mutating sys.path.",
                    )
                )
    return findings


def _collect_module_importers(repo_root: Path, target_rel: str) -> set[str]:
    """Fast non-test AST scan across fractalpus/, scripts/, and hooks/ for importers of target_rel."""
    target_mod = target_rel[:-3].replace("/", ".")
    target_stem = Path(target_rel).stem
    target_pkg_parts = target_mod.split(".")
    importers: set[str] = set()

    for subdir in ("fractalpus", "scripts", "hooks"):
        base = repo_root / subdir
        if not base.is_dir():
            continue
        for py_file in sorted(base.rglob("*.py")):
            try:
                rel = py_file.resolve().relative_to(repo_root.resolve()).as_posix()
            except ValueError:
                continue
            if rel == target_rel:
                continue
            parts = rel.split("/")
            if "tests" in parts or "test" in parts or parts[-1].startswith("test_") or parts[-1].endswith("_test.py"):
                continue
            tree = _parse_python_file(py_file)
            if tree is None:
                continue

            cur_mod = rel[:-3].replace("/", ".")
            if cur_mod.endswith(".__init__"):
                cur_pkg = cur_mod[: -len(".__init__")]
            else:
                cur_pkg = cur_mod.rsplit(".", 1)[0] if "." in cur_mod else ""

            matched = False
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == target_mod or alias.name.startswith(target_mod + "."):
                            matched = True
                            break
                elif isinstance(node, ast.ImportFrom):
                    level = int(getattr(node, "level", 0) or 0)
                    mod_name = node.module or ""
                    if level > 0:
                        pkg_parts = cur_pkg.split(".") if cur_pkg else []
                        keep = max(0, len(pkg_parts) - (level - 1))
                        resolved_base = ".".join(pkg_parts[:keep])
                        full_mod = (
                            f"{resolved_base}.{mod_name}".strip(".")
                            if mod_name
                            else resolved_base
                        )
                    else:
                        full_mod = mod_name

                    if full_mod == target_mod or full_mod.startswith(target_mod + "."):
                        matched = True
                    elif level > 0 or full_mod == ".".join(target_pkg_parts[:-1]):
                        for alias in node.names:
                            if alias.name == target_stem or alias.name == "*":
                                if not full_mod or full_mod == ".".join(target_pkg_parts[:-1]):
                                    matched = True
                                    break
                elif isinstance(node, ast.Call):
                    func_name = ""
                    if isinstance(node.func, ast.Name):
                        func_name = node.func.id
                    elif isinstance(node.func, ast.Attribute):
                        func_name = node.func.attr
                    if func_name in _DYNAMIC_LOADER_NAMES and node.args:
                        first_arg = node.args[0]
                        if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
                            arg_val = first_arg.value.strip()
                            if arg_val in {target_mod, target_stem} or arg_val.endswith("." + target_stem):
                                matched = True
                if matched:
                    break

            if matched:
                importers.add(rel)

    return importers


def _detect_borax_in_file(repo_root: Path, rel: str) -> list[TriageFinding]:
    findings: list[TriageFinding] = []
    tree = _parse_python_file(repo_root / rel)
    if tree is None:
        return findings

    class _Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.protocol_stack: list[bool] = []
            self.fn_stack: list[str] = []
            self.skip_fn_stack: list[bool] = []

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            self.protocol_stack.append(_is_protocol_class(node))
            self.generic_visit(node)
            self.protocol_stack.pop()

        def _visit_fn(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            in_protocol = bool(self.protocol_stack and self.protocol_stack[-1])
            skip = in_protocol or _has_abstract_or_overload_decorator(node)
            self.fn_stack.append(node.name)
            self.skip_fn_stack.append(skip)
            self.generic_visit(node)
            self.skip_fn_stack.pop()
            self.fn_stack.pop()

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self._visit_fn(node)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self._visit_fn(node)

        def visit_Raise(self, node: ast.Raise) -> None:
            if self.skip_fn_stack and self.skip_fn_stack[-1]:
                return
            exc = node.exc
            if exc is None:
                return
            is_not_impl = False
            if isinstance(exc, ast.Name) and exc.id == "NotImplementedError":
                is_not_impl = True
            elif isinstance(exc, ast.Call):
                fn = exc.func
                if isinstance(fn, ast.Name) and fn.id == "NotImplementedError":
                    is_not_impl = True
                elif isinstance(fn, ast.Attribute) and fn.attr == "NotImplementedError":
                    is_not_impl = True
            if is_not_impl:
                sym = self.fn_stack[-1] if self.fn_stack else "<module>"
                findings.append(
                    TriageFinding(
                        code="BORAX_UNWIRED_OR_STUB",
                        severity="BLOCK",
                        path=rel,
                        line=int(getattr(node, "lineno", 1)),
                        message=f"Active non-abstract function `{sym}` raises NotImplementedError in `{rel}`.",
                        remediation="Implement real production logic or mark the method as ABC/@abstractmethod or inside a Protocol.",
                    )
                )

        def visit_Call(self, node: ast.Call) -> None:
            for kw in node.keywords:
                if kw.arg and (kw.arg == "handler" or kw.arg.endswith("_handler")):
                    val = kw.value
                    dict_node: ast.Dict | None = None
                    if isinstance(val, ast.Lambda) and isinstance(val.body, ast.Dict):
                        dict_node = val.body
                    elif isinstance(val, ast.Dict):
                        dict_node = val
                    if dict_node is not None:
                        marker = _dict_marker_hit(dict_node)
                        if marker is not None:
                            sym = self.fn_stack[-1] if self.fn_stack else kw.arg
                            findings.append(
                                TriageFinding(
                                    code="BORAX_UNWIRED_OR_STUB",
                                    severity="BLOCK",
                                    path=rel,
                                    line=int(getattr(kw, "lineno", getattr(node, "lineno", 1))),
                                    message=f"Keyword argument `{kw.arg}` in `{sym}` passes a marker dict containing {marker}.",
                                    remediation="Replace the placeholder dict handler with a real production implementation.",
                                )
                            )
            self.generic_visit(node)

    _Visitor().visit(tree)
    return findings


def _load_borax_audit_module(repo_root: Path) -> Any | None:
    try:
        from scripts import borax_stub_audit as mod  # type: ignore[import-not-found]
        return mod
    except ImportError:
        pass
    mod_name = "_worktree_borax_stub_audit"
    script_path = (repo_root / "scripts" / "borax_stub_audit.py").resolve()
    existing = sys.modules.get(mod_name)
    if existing is not None:
        existing_file = getattr(existing, "__file__", None)
        if existing_file and Path(existing_file).resolve() == script_path:
            return existing
    if not script_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(mod_name, str(script_path))
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(mod_name, None)
        return None
    return module


def _has_matching_test_on_disk(repo_root: Path, stem: str) -> bool:
    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
        return False
    exact = tests_dir / f"test_{stem}.py"
    if exact.is_file():
        return True
    for candidate in tests_dir.glob("test_*.py"):
        if stem in candidate.stem:
            return True
    return False


def run_static_detectors(
    repo_root: Path,
    diff_ctx: Mapping[str, Any],
    *,
    full_borax: bool = False,
) -> list[TriageFinding]:
    """Run the 4 mandatory deterministic pre-PR static detectors."""
    root = Path(repo_root).resolve()
    changed_files: list[str] = [str(f) for f in diff_ctx.get("changed_files", ())]
    new_files: set[str] = {str(f) for f in diff_ctx.get("new_files", ())}
    has_issue_close = bool(diff_ctx.get("has_issue_close", False))
    has_tests = bool(diff_ctx.get("has_tests", False))

    findings: list[TriageFinding] = []

    # 1. MISSING_ISSUE_CLOSE (WARN)
    if changed_files and not has_issue_close:
        findings.append(
            TriageFinding(
                code="MISSING_ISSUE_CLOSE",
                severity="WARN",
                path="PR",
                line=0,
                message="PR body and commit messages do not contain an issue-closing reference (e.g. 'Closes #123').",
                remediation="Add 'Closes #<issue>' or 'Fixes #<issue>' to the PR body or commit message.",
            )
        )

    # 2. TEST_COVERAGE_GAP (WARN)
    changed_prod_py = [f for f in changed_files if _is_prod_py_file(f)]
    flagged_test_gap: set[str] = set()
    if changed_prod_py and not has_tests:
        for rel in changed_prod_py:
            flagged_test_gap.add(rel)
            findings.append(
                TriageFinding(
                    code="TEST_COVERAGE_GAP",
                    severity="WARN",
                    path=rel,
                    line=1,
                    message=f"Production Python file `{rel}` changed without any changed `tests/test_*.py` file in the diff.",
                    remediation="Add or update a matching pytest file under `tests/test_*.py`.",
                )
            )
    for rel in changed_prod_py:
        if rel in new_files and rel not in flagged_test_gap:
            stem = Path(rel).stem
            if not _has_matching_test_on_disk(root, stem):
                findings.append(
                    TriageFinding(
                        code="TEST_COVERAGE_GAP",
                        severity="WARN",
                        path=rel,
                        line=1,
                        message=f"New production module `{rel}` lacks a corresponding `tests/test_{stem}.py` file on disk.",
                        remediation=f"Create `tests/test_{stem}.py` covering the new module's behavior.",
                    )
                )

    # 3. SYS_PATH_MUTATION (BLOCK)
    findings.extend(_detect_sys_path_mutations(root, changed_files))

    # 4. BORAX_UNWIRED_OR_STUB (BLOCK)
    seen_borax_keys: set[tuple[str, int]] = set()
    changed_fractalpus_py = [
        f for f in changed_files if f.startswith("fractalpus/") and f.endswith(".py")
    ]
    for rel in changed_fractalpus_py:
        for finding in _detect_borax_in_file(root, rel):
            seen_borax_keys.add((finding.path, finding.line))
            findings.append(finding)
        stem = Path(rel).stem
        if rel in new_files and stem not in _EXCLUDED_UNWIRED_STEMS:
            importers = _collect_module_importers(root, rel)
            if not importers:
                key = (rel, 1)
                if key not in seen_borax_keys:
                    seen_borax_keys.add(key)
                    findings.append(
                        TriageFinding(
                            code="BORAX_UNWIRED_OR_STUB",
                            severity="BLOCK",
                            path=rel,
                            line=1,
                            message=f"New module `{rel}` has 0 non-test importers across `fractalpus/`, `scripts/`, and `hooks/`.",
                            remediation="Wire this module into a live production entrypoint or remove unused code.",
                        )
                    )

    if full_borax and changed_files:
        changed_set = set(changed_files)
        borax_mod = _load_borax_audit_module(root)
        if borax_mod is not None and hasattr(borax_mod, "run_borax_stub_audit"):
            try:
                borax_report = borax_mod.run_borax_stub_audit(root)
                for alarm in getattr(borax_report, "alarms", ()):
                    alarm_path = str(getattr(alarm, "path", "")).replace("\\", "/")
                    alarm_line = int(getattr(alarm, "line", 1))
                    if alarm_path in changed_set and (alarm_path, alarm_line) not in seen_borax_keys:
                        seen_borax_keys.add((alarm_path, alarm_line))
                        findings.append(
                            TriageFinding(
                                code="BORAX_UNWIRED_OR_STUB",
                                severity="BLOCK",
                                path=alarm_path,
                                line=alarm_line,
                                message=str(getattr(alarm, "message", alarm_path)),
                                remediation=str(getattr(alarm, "remediation", "Resolve Borax audit alarm.")),
                            )
                        )
            except Exception:
                pass

    return findings


def _extract_trace_command(record: Mapping[str, Any]) -> str:
    for key in ("argv_template", "command_skeleton", "signature"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, list) and val:
            joined = " ".join(str(x).strip() for x in val if str(x).strip())
            if joined:
                return joined

    for key in ("command", "cmd", "CommandLine"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()

    tool_input = record.get("tool_input")
    if isinstance(tool_input, Mapping):
        for key in ("CommandLine", "command", "cmd"):
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()

    tool_name = record.get("tool_name")
    if isinstance(tool_name, str) and tool_name.strip():
        return tool_name.strip()

    return ""


def _normalize_trace_command(raw_cmd: str) -> str:
    text = raw_cmd.strip()
    if not text:
        return ""
    text = _UUID_RE.sub("<UUID>", text)
    text = _WIN_PATH_RE.sub("<PATH>", text)
    text = _POSIX_PATH_RE.sub("<PATH>", text)
    text = _REL_PATH_RE.sub("<PATH>", text)
    text = _SHA_RE.sub("<SHA>", text)
    text = _ISSUE_NUM_RE.sub("#<NUM>", text)
    text = _NUM_RE.sub("<NUM>", text)
    text = _WS_RE.sub(" ", text).strip()
    return text


def _suggest_script_name(sequence: Sequence[str]) -> str:
    tokens: list[str] = []
    for step in sequence:
        cleaned = re.sub(r"<[A-Z]+>", " ", step.lower())
        slug = _SLUG_RE.sub("_", cleaned).strip("_")
        if slug:
            for part in slug.split("_"):
                if part and part not in {"py", "exe"}:
                    tokens.append(part)
                if len(tokens) >= 4:
                    break
        if len(tokens) >= 4:
            break
    base = "_".join(tokens[:4]) if tokens else "repeated_workflow"
    return f"smart_{base}"


def _read_tail_lines(
    path: Path,
    max_lines: int,
    *,
    chunk_size: int = 65536,
) -> list[str]:
    """Read up to the last `max_lines` non-empty lines by seeking backward from EOF."""
    if max_lines <= 0:
        return []
    effective_chunk = max(1, int(chunk_size))
    chunks: list[bytes] = []
    newline_count = 0
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            pos = fh.tell()
            if pos <= 0:
                return []
            while pos > 0 and newline_count <= max_lines:
                read_size = min(effective_chunk, pos)
                pos -= read_size
                fh.seek(pos)
                chunk = fh.read(read_size)
                chunks.append(chunk)
                newline_count += chunk.count(b"\n")
    except OSError:
        return []

    data = b"".join(reversed(chunks))
    if pos == 0 and data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]

    raw_lines = data.split(b"\n")
    if pos > 0 and raw_lines:
        raw_lines = raw_lines[1:]
    while raw_lines and not raw_lines[-1].strip():
        raw_lines.pop()
    raw_lines = [ln for ln in raw_lines if ln.strip()]
    return [raw.decode("utf-8", errors="replace") for raw in raw_lines[-max_lines:]]


def mine_smartscript_candidates(
    traces_path: str | Path | None = DEFAULT_TRACES_PATH,
    *,
    max_lines: int = 5000,
    min_repeats: int = 3,
    window_size: int = 2,
) -> list[SmartScriptCandidate]:
    """Strictly read-only mining of repeated 1..window_size-step commands from cognitive_traces.jsonl."""
    if traces_path is None:
        return []
    tail_limit = int(max_lines)
    if tail_limit <= 0:
        return []
    path = Path(traces_path)
    if not path.is_file():
        return []

    repeat_floor = max(1, int(min_repeats))
    max_seq_len = max(1, int(window_size))

    tail_lines = _read_tail_lines(path, tail_limit)

    commands: list[str] = []
    for raw_line in tail_lines:
        try:
            obj = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        extracted = _extract_trace_command(obj)
        normalized = _normalize_trace_command(extracted)
        if normalized:
            commands.append(normalized)

    if not commands:
        return []

    seq_counts: Counter[tuple[str, ...]] = Counter()
    total_cmds = len(commands)
    for n in range(1, max_seq_len + 1):
        if total_cmds < n:
            break
        for i in range(total_cmds - n + 1):
            seq = tuple(commands[i : i + n])
            seq_counts[seq] += 1

    candidates: list[SmartScriptCandidate] = []
    for seq, count in seq_counts.items():
        if count < repeat_floor:
            continue
        digest = hashlib.sha256("|".join(seq).encode("utf-8")).hexdigest()[:10]
        est_savings = max(1, (count - 1) * (40 * len(seq) + 20))
        candidates.append(
            SmartScriptCandidate(
                candidate_id=f"ssc-{digest}",
                sequence=seq,
                occurrences=count,
                estimated_token_savings=est_savings,
                suggested_name=_suggest_script_name(seq),
                advisory_only=True,
            )
        )

    candidates.sort(
        key=lambda c: (-c.estimated_token_savings, -c.occurrences, c.candidate_id)
    )
    return candidates[:_MAX_MINED_CANDIDATES]


def _should_use_fast_path(
    diff_ctx: Mapping[str, Any],
    findings: Sequence[TriageFinding],
    *,
    force_live: bool,
) -> bool:
    if force_live or findings:
        return False
    changed_files: list[str] = [str(f) for f in diff_ctx.get("changed_files", ())]
    if not changed_files:
        return True
    exts = [_extension_key(f) for f in changed_files]
    if all(ext in _DOC_EXTENSIONS for ext in exts):
        return True
    total_delta = int(diff_ctx.get("lines_added", 0)) + int(diff_ctx.get("lines_removed", 0))
    if (
        len(changed_files) <= 2
        and all(ext in _NON_CODE_EXTENSIONS for ext in exts)
        and total_delta < 40
    ):
        return True
    return False


def _deterministic_risk_tier(
    diff_ctx: Mapping[str, Any],
    findings: Sequence[TriageFinding],
) -> str:
    codes = {f.code for f in findings}
    if "SYS_PATH_MUTATION" in codes:
        return "critical"
    if "BORAX_UNWIRED_OR_STUB" in codes:
        return "high"
    subsystems = set(diff_ctx.get("subsystems", ()))
    if any(f.severity == "WARN" for f in findings) or bool(subsystems & _CORE_SUBSYSTEMS):
        return "medium"
    return "low"


def _compute_verdict(findings: Sequence[TriageFinding], risk_tier: str) -> str:
    if any(f.severity == "BLOCK" for f in findings):
        return "BLOCK"
    if any(f.severity == "WARN" for f in findings) or risk_tier in {"high", "critical"}:
        return "WARN"
    return "PASS"


def _normalize_answers_map(raw_answers: Any) -> dict[str, Any]:
    if isinstance(raw_answers, Mapping):
        return {str(k): v for k, v in raw_answers.items()}
    if isinstance(raw_answers, list):
        out: dict[str, Any] = {}
        for item in raw_answers:
            if isinstance(item, Mapping) and "id" in item:
                out[str(item["id"])] = item
        return out
    return {}


def _extract_risk_and_merge(
    answer_payload: Mapping[str, Any] | None,
) -> tuple[str | None, dict[str, float] | None, float | None]:
    if not isinstance(answer_payload, Mapping):
        return None, None, None
    answers_map = _normalize_answers_map(answer_payload.get("answers"))
    pr_risk = answers_map.get("pr_risk")
    merge_ready = answers_map.get("merge_ready")

    risk_probs: dict[str, float] | None = None
    risk_tier: str | None = None

    if isinstance(pr_risk, Mapping):
        probs_raw = pr_risk.get("probabilities")
        if isinstance(probs_raw, Mapping):
            parsed: dict[str, float] = {}
            for k, v in probs_raw.items():
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    parsed[str(k)] = float(v)
            if parsed:
                risk_probs = parsed
                best = max(
                    parsed.items(),
                    key=lambda kv: (kv[1], _RISK_ORDER.get(kv[0], -1)),
                )[0]
                if best in _RISK_ORDER:
                    risk_tier = best
        if risk_tier is None:
            for key in ("choice", "value", "answer", "selected"):
                val = pr_risk.get(key)
                if isinstance(val, str) and val.strip().lower() in _RISK_ORDER:
                    risk_tier = val.strip().lower()
                    break
    elif isinstance(pr_risk, str) and pr_risk.strip().lower() in _RISK_ORDER:
        risk_tier = pr_risk.strip().lower()

    merge_prob: float | None = None
    if isinstance(merge_ready, Mapping):
        for key in ("noul", "probability", "value", "answer"):
            val = merge_ready.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                merge_prob = float(val)
                break
    elif isinstance(merge_ready, (int, float)) and not isinstance(merge_ready, bool):
        merge_prob = float(merge_ready)

    return risk_tier, risk_probs, merge_prob


def _load_script_file(mod_name: str, path: Path) -> Any:
    """Load a worktree-local Python file without mutating sys.path."""
    resolved = path.resolve()
    existing = sys.modules.get(mod_name)
    if existing is not None:
        existing_file = getattr(existing, "__file__", None)
        if existing_file:
            try:
                if Path(existing_file).resolve() == resolved:
                    return existing
            except OSError:
                pass
    if not resolved.is_file():
        raise ImportError(f"Worktree script file not found: {resolved}")
    spec = importlib.util.spec_from_file_location(mod_name, str(resolved))
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to create module spec for: {resolved}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(mod_name, None)
        raise
    return module


def _load_jev_modules() -> tuple[Any, Any]:
    """Load jev_adapter and jev_receipts, preferring package imports for test hooks."""
    try:
        from fractalpus import jev_adapter as _jev_adapter
        from fractalpus import jev_receipts as _jev_receipts

        return _jev_adapter, _jev_receipts
    except ImportError:
        scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
        adapter_mod = _load_script_file(
            "_worktree_jev_adapter", scripts_dir / "jev_adapter.py"
        )
        receipts_mod = _load_script_file(
            "_worktree_jev_receipts", scripts_dir / "jev_receipts.py"
        )
        return adapter_mod, receipts_mod


def format_triage_markdown(report: JevTriageReport | Mapping[str, Any]) -> str:
    """Render a concise Markdown summary for PR comments or CLI output."""
    if isinstance(report, Mapping):
        verdict = report.get("verdict", "")
        risk_tier = report.get("risk_tier", "")
        fast_path_used = bool(report.get("fast_path_used", False))
        jev_status = report.get("jev_status", "")
        jev_called = bool(report.get("jev_called", False))
        live_verified = bool(report.get("live_verified", False))
        jev_model = report.get("jev_model", "")
        total_latency_ms = float(report.get("total_latency_ms", 0.0) or 0.0)
        changed_files = report.get("changed_files") or ()
        diff_stats = report.get("diff_stats") or {}
        jev_latency_ms = report.get("jev_latency_ms")
        merge_ready_prob = report.get("merge_ready_prob")
        call_id = report.get("call_id")
        receipt_verified = bool(report.get("receipt_verified", False))
        findings = report.get("findings") or ()
        smartscript_candidates = report.get("smartscript_candidates") or ()
    else:
        verdict = report.verdict
        risk_tier = report.risk_tier
        fast_path_used = report.fast_path_used
        jev_status = report.jev_status
        jev_called = report.jev_called
        live_verified = report.live_verified
        jev_model = report.jev_model
        total_latency_ms = report.total_latency_ms
        changed_files = report.changed_files
        diff_stats = report.diff_stats
        jev_latency_ms = report.jev_latency_ms
        merge_ready_prob = report.merge_ready_prob
        call_id = report.call_id
        receipt_verified = report.receipt_verified
        findings = report.findings
        smartscript_candidates = report.smartscript_candidates

    lines = [
        f"## Jev System-1 Pre-PR Triage — `{verdict}`",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Risk Tier | `{risk_tier}` |",
        f"| Fast-Path Used | `{fast_path_used}` |",
        f"| Jev Status | `{jev_status}` (called=`{jev_called}`, live_verified=`{live_verified}`) |",
        f"| Model | `{jev_model}` |",
        f"| Total Latency | `{total_latency_ms:.1f} ms` |",
        f"| Changed Files | `{len(changed_files)}` (+{diff_stats.get('lines_added', 0)} / -{diff_stats.get('lines_removed', 0)}) |",
    ]
    if jev_latency_ms is not None:
        lines.append(f"| Jev Wall Latency | `{jev_latency_ms} ms` |")
    if merge_ready_prob is not None:
        lines.append(f"| Merge-Ready Prob | `{float(merge_ready_prob):.3f}` |")
    if call_id:
        lines.append(f"| Receipt | verified=`{receipt_verified}` call_id=`{call_id}` |")

    lines.append("")
    lines.append(f"### Findings ({len(findings)})")
    if findings:
        for f in findings:
            if isinstance(f, Mapping):
                f_severity = f.get("severity", "")
                f_code = f.get("code", "")
                f_path = f.get("path", "")
                f_line = f.get("line", 0)
                f_message = f.get("message", "")
            else:
                f_severity = f.severity
                f_code = f.code
                f_path = f.path
                f_line = f.line
                f_message = f.message
            loc = f"{f_path}:{f_line}" if f_line else f_path
            lines.append(f"- **[{f_severity}] `{f_code}`** (`{loc}`): {f_message}")
    else:
        lines.append("- None")

    if smartscript_candidates:
        lines.append("")
        lines.append(f"### SmartScript Candidates (advisory only, {len(smartscript_candidates)})")
        for c in smartscript_candidates[:5]:
            if isinstance(c, Mapping):
                c_name = c.get("suggested_name", "")
                c_occ = c.get("occurrences", 0)
                c_tok = c.get("estimated_token_savings", 0)
                c_seq = c.get("sequence") or ()
            else:
                c_name = c.suggested_name
                c_occ = c.occurrences
                c_tok = c.estimated_token_savings
                c_seq = c.sequence
            seq_str = " -> ".join(c_seq)
            lines.append(
                f"- `{c_name}` ({c_occ}x, ~{c_tok} tok est.): `{seq_str}`"
            )

    return "\n".join(lines) + "\n"


format_markdown_summary = format_triage_markdown


def run_jev_triage_reflex(
    *,
    repo_root: str | Path | None = None,
    base: str = "origin/main",
    head: str = "HEAD",
    files: Sequence[str | Path] | None = None,
    pr_body: str = "",
    pr_body_file: str | Path | None = None,
    traces_path: str | Path | None = None,
    receipts_path: str | Path | None = None,
    model: str = DEFAULT_MODEL,
    live: bool = False,
    force_live: bool = False,
    offline: bool = False,
    full_borax: bool = False,
    opener: Any = None,
) -> JevTriageReport:
    """Run static pre-PR detectors, Jev System-1 triage (or fast-path), and trace mining."""
    t_start = time.perf_counter()
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()

    effective_traces = (
        Path(traces_path)
        if traces_path is not None
        else (root / DEFAULT_TRACES_PATH)
    )
    effective_receipts = (
        Path(receipts_path)
        if receipts_path is not None
        else (root / DEFAULT_RECEIPTS_PATH)
    )

    diff_ctx = collect_diff_context(
        root,
        base=base,
        head=head,
        files=files,
        pr_body=pr_body,
        pr_body_file=pr_body_file,
    )
    findings = run_static_detectors(root, diff_ctx, full_borax=full_borax)
    smartscript_candidates = mine_smartscript_candidates(effective_traces)

    compact_state = build_compact_jev_state(diff_ctx, findings)
    payload_bytes = len(
        json.dumps(compact_state, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    )
    changed_files_tuple = tuple(diff_ctx["changed_files"])
    diff_stats: dict[str, Any] = {
        "files_count": len(changed_files_tuple),
        "lines_added": int(diff_ctx["lines_added"]),
        "lines_removed": int(diff_ctx["lines_removed"]),
        "extensions": dict(diff_ctx["extensions"]),
        "subsystems": list(diff_ctx["subsystems"]),
        "payload_bytes": payload_bytes,
    }

    fast_path_used = _should_use_fast_path(diff_ctx, findings, force_live=force_live)
    jev_called = False
    live_verified = False
    jev_status = "skipped"
    jev_model = str(model or DEFAULT_MODEL)
    jev_latency_ms: int | None = None
    decision_latency_ms: int | None = None
    merge_ready_prob: float | None = None
    risk_probabilities: dict[str, float] | None = None
    call_id: str | None = None
    input_sha256: str | None = None
    response_sha256: str | None = None
    ledger_sha256: str | None = None
    receipt_verified = False
    report_receipts_path: str | None = None
    risk_tier = _deterministic_risk_tier(diff_ctx, findings)

    if fast_path_used:
        jev_status = "fast_path"
        risk_tier = "low"
    elif offline:
        jev_status = "offline"
    elif live or force_live:
        jev_called = True
        report_receipts_path = str(effective_receipts)
        _jev_adapter, _jev_receipts = _load_jev_modules()
        from .jev_receipt_lock import (
            ensure_locked_receipt_writer as _ensure_locked_receipt_writer,
        )

        _ensure_locked_receipt_writer(_jev_receipts)
        _ensure_locked_receipt_writer(getattr(_jev_adapter, "_receipts_mod", None))

        questions = [
            {
                "id": "pr_risk",
                "type": "choice",
                "instructions": "Classify overall merge risk tier for this PR change summary.",
                "criteria": {
                    "low": "Docs/trivial/low-risk",
                    "medium": "Localized feature/fix with tests",
                    "high": "Multi-file/core logic or missing tests/warnings",
                    "critical": "Safety/blocker/sys.path/stub risk",
                },
            },
            {
                "id": "merge_ready",
                "type": "noul",
                "instructions": "Is this PR safe and ready to merge without blocking issues?",
            },
        ]

        t_jev = time.perf_counter()
        try:
            decision = _jev_adapter.ask_pack(
                compact_state,
                questions,
                model=jev_model,
                caller_scope="fractalpus.jev.triage_reflex",
                receipt_ledger_path=effective_receipts,
                emit_receipt=True,
                max_retries=0,
                timeout_s=5.0,
                opener=opener,
            )
            jev_latency_ms = int((time.perf_counter() - t_jev) * 1000)
            decision_latency_ms = int(decision.latency_ms)
            jev_status = str(decision.status)
            jev_model = str(
                decision.answered_model or decision.requested_model or jev_model
            )
            call_id = decision.call_id
            input_sha256 = decision.input_sha256
            response_sha256 = decision.response_sha256

            # A valid chain head may belong to another call. Only the matching,
            # verified row can attest to this input and response.
            if (
                effective_receipts.is_file()
                and call_id
                and decision.receipt_emitted is True
                and re.fullmatch(r"[0-9a-f]{64}", input_sha256 or "")
                and re.fullmatch(r"[0-9a-f]{64}", response_sha256 or "")
            ):
                matched_rec = _jev_receipts.find_receipt_by_call_id(effective_receipts, call_id)
                if (
                    isinstance(matched_rec, Mapping)
                    and matched_rec.get("caller_scope") == "fractalpus.jev.triage_reflex"
                    and matched_rec.get("input_sha256") == input_sha256
                    and matched_rec.get("response_sha256") == response_sha256
                    and matched_rec.get("model") == jev_model
                    and matched_rec.get("status") == decision.status
                    and matched_rec.get("cache_hit") is False
                    and re.fullmatch(r"[0-9a-f]{64}", matched_rec.get("receipt_sha256") or "")
                    and _jev_receipts.verify_receipt_chain(effective_receipts).get("ok") is True
                ):
                    ledger_sha256 = matched_rec["receipt_sha256"]
                    receipt_verified = True

            if receipt_verified and decision.status == "ok" and decision.answer is not None:
                live_verified = True
                parsed_tier, parsed_probs, parsed_merge = _extract_risk_and_merge(
                    decision.answer
                )
                if parsed_tier is not None:
                    risk_tier = parsed_tier
                risk_probabilities = parsed_probs
                merge_ready_prob = parsed_merge
        except Exception as exc:
            jev_latency_ms = int((time.perf_counter() - t_jev) * 1000)
            jev_status = "unavailable"
            live_verified = False
            _ = _jev_receipts.redact_error_summary(f"{type(exc).__name__}: {exc}")

    verdict = _compute_verdict(findings, risk_tier)
    total_latency_ms = (time.perf_counter() - t_start) * 1000.0

    draft = JevTriageReport(
        schema_version=SCHEMA_VERSION,
        verdict=verdict,
        risk_tier=risk_tier,
        fast_path_used=fast_path_used,
        jev_called=jev_called,
        live_verified=live_verified,
        jev_status=jev_status,
        jev_model=jev_model,
        jev_latency_ms=jev_latency_ms,
        decision_latency_ms=decision_latency_ms,
        total_latency_ms=total_latency_ms,
        merge_ready_prob=merge_ready_prob,
        risk_probabilities=risk_probabilities,
        call_id=call_id,
        input_sha256=input_sha256,
        response_sha256=response_sha256,
        ledger_sha256=ledger_sha256,
        receipt_verified=receipt_verified,
        receipts_path=report_receipts_path,
        changed_files=changed_files_tuple,
        diff_stats=diff_stats,
        findings=tuple(findings),
        smartscript_candidates=tuple(smartscript_candidates),
        markdown_summary="",
    )
    summary_md = format_triage_markdown(draft)
    return JevTriageReport(
        schema_version=draft.schema_version,
        verdict=draft.verdict,
        risk_tier=draft.risk_tier,
        fast_path_used=draft.fast_path_used,
        jev_called=draft.jev_called,
        live_verified=draft.live_verified,
        jev_status=draft.jev_status,
        jev_model=draft.jev_model,
        jev_latency_ms=draft.jev_latency_ms,
        decision_latency_ms=draft.decision_latency_ms,
        total_latency_ms=draft.total_latency_ms,
        merge_ready_prob=draft.merge_ready_prob,
        risk_probabilities=draft.risk_probabilities,
        call_id=draft.call_id,
        input_sha256=draft.input_sha256,
        response_sha256=draft.response_sha256,
        ledger_sha256=draft.ledger_sha256,
        receipt_verified=draft.receipt_verified,
        receipts_path=draft.receipts_path,
        changed_files=draft.changed_files,
        diff_stats=draft.diff_stats,
        findings=draft.findings,
        smartscript_candidates=draft.smartscript_candidates,
        markdown_summary=summary_md,
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sub-200ms Jev System-1 pre-PR triage and cognitive-trace mining reflex."
    )
    parser.add_argument("--repo-root", default=None, help="Repository root path.")
    parser.add_argument("--base", default="origin/main", help="Git base ref for diff.")
    parser.add_argument("--head", default="HEAD", help="Git head ref for diff.")
    parser.add_argument("--files", nargs="*", default=None, help="Explicit changed files list.")
    parser.add_argument("--pr-body", default="", help="Inline PR body text.")
    parser.add_argument("--pr-body-file", default=None, help="Path to file containing PR body.")
    parser.add_argument("--traces-path", default=None, help="Path to cognitive_traces.jsonl.")
    parser.add_argument("--receipts-path", default=None, help="Path to jev_receipts.jsonl.")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Jev model name.")
    parser.add_argument("--live", action="store_true", help="Call Jev System-1 when not on fast-path.")
    parser.add_argument("--force-live", action="store_true", help="Force Jev call even for fast-path diffs.")
    parser.add_argument("--offline", action="store_true", help="Disable live Jev calls.")
    parser.add_argument("--full-borax", action="store_true", help="Also invoke full borax_stub_audit.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report.")
    parser.add_argument("--markdown-out", default=None, help="Write Markdown summary to path.")
    parser.add_argument("--strict", action="store_true", help="Exit 1 on BLOCK verdict.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    report = run_jev_triage_reflex(
        repo_root=args.repo_root,
        base=args.base,
        head=args.head,
        files=args.files,
        pr_body=args.pr_body,
        pr_body_file=args.pr_body_file,
        traces_path=args.traces_path,
        receipts_path=args.receipts_path,
        model=args.model,
        live=args.live,
        force_live=args.force_live,
        offline=args.offline,
        full_borax=args.full_borax,
    )

    if args.markdown_out:
        out_path = Path(args.markdown_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(report.markdown_summary, encoding="utf-8")

    if args.as_json:
        sys.stdout.write(report.to_json() + "\n")
    else:
        sys.stdout.write(report.markdown_summary)

    if args.strict and report.verdict == "BLOCK":
        return 1
    return 0


_EXPERIENTIAL_UI_EXTENSIONS: frozenset[str] = frozenset(
    {".html", ".htm", ".css", ".scss", ".svg", ".tsx", ".jsx", ".vue", ".svelte"}
)
_EXPERIENTIAL_UI_TOKENS: tuple[str, ...] = (
    "ui",
    "frontend",
    "browser",
    "portal",
    "visual",
    "render",
    "widget",
    "component",
    "view",
    "template",
    "gh_pool",
)


def collect_experiential_ui_paths(changed_files: Sequence[str]) -> tuple[str, ...]:
    """Return changed repo-relative paths touching UI, visual, or portal surfaces."""
    matched: list[str] = []
    for raw in changed_files:
        norm = str(raw).strip().replace("\\", "/")
        if not norm:
            continue
        low = norm.lower()
        ext = Path(low).suffix
        stem = Path(low).stem
        parts = set(re.split(r"[/._-]+", low))
        segments = set(re.split(r"[/]+", low))
        if ext in _EXPERIENTIAL_UI_EXTENSIONS or any(
            tok in parts or tok in segments or tok == stem
            for tok in _EXPERIENTIAL_UI_TOKENS
        ):
            matched.append(norm)
    return tuple(sorted(set(matched)))


def build_portal_triage_signals(
    report: JevTriageReport | Mapping[str, Any],
) -> dict[str, Any]:
    """Distill a JevTriageReport into compact portal synthesis & oracle routing signals."""
    data = report.to_dict() if hasattr(report, "to_dict") else dict(report)
    verdict = str(data.get("verdict") or "ALLOW")
    risk_tier = str(data.get("risk_tier") or "low").lower()
    changed_files = tuple(str(f) for f in (data.get("changed_files") or ()))
    raw_findings = data.get("findings") or ()
    finding_codes = sorted(
        {
            str(f.get("code") if isinstance(f, Mapping) else getattr(f, "code", "")).strip()
            for f in raw_findings
            if (isinstance(f, Mapping) and f.get("code")) or getattr(f, "code", "")
        }
    )
    smartscript_candidates = data.get("smartscript_candidates") or ()
    ui_paths = collect_experiential_ui_paths(changed_files)
    requires_ui_check = bool(ui_paths)
    has_test_files = any(_is_test_py_file(f) for f in changed_files)
    has_prod_files = any(_is_prod_py_file(f) for f in changed_files)
    risk_elevated = risk_tier in {"high", "critical"}
    stub_or_gap = any(
        code in {"BORAX_UNWIRED_OR_STUB", "TEST_COVERAGE_GAP"} for code in finding_codes
    )
    requires_tdd_theater_audit = bool(
        risk_elevated or stub_or_gap or (has_test_files and has_prod_files) or requires_ui_check
    )

    combos: list[str] = []
    if requires_ui_check:
        combos.extend(["browser_jev_visual_reflex", "ghost_hands_live_qa_loop"])
    if risk_elevated or stub_or_gap or verdict != "ALLOW":
        combos.append("tournament_jev_repograph")
    if smartscript_candidates:
        combos.append("smartscripts_sleep_flywheel")
    dedup_combos = tuple(dict.fromkeys(combos))

    return {
        "schema_version": "fractalpus.portal_triage_signals.v1",
        "verdict": verdict,
        "risk_tier": risk_tier,
        "fast_path_used": bool(data.get("fast_path_used", False)),
        "live_verified": bool(data.get("live_verified", False)),
        "jev_status": str(data.get("jev_status") or "skipped"),
        "finding_codes": finding_codes,
        "changed_files": list(changed_files),
        "ui_paths": list(ui_paths),
        "requires_experiential_ui_check": requires_ui_check,
        "requires_tdd_theater_audit": requires_tdd_theater_audit,
        "recommended_portal_combos": list(dedup_combos),
        "smartscript_candidate_count": len(smartscript_candidates),
        "privacy_rail": "synthetic_local_only",
    }


__all__ = [
    "SCHEMA_VERSION",
    "DEFAULT_MODEL",
    "MAX_STATE_PAYLOAD_BYTES",
    "DEFAULT_TRACES_PATH",
    "DEFAULT_RECEIPTS_PATH",
    "ISSUE_CLOSE_RE",
    "TriageFinding",
    "SmartScriptCandidate",
    "JevTriageReport",
    "collect_diff_context",
    "collect_experiential_ui_paths",
    "build_portal_triage_signals",
    "run_static_detectors",
    "build_compact_jev_state",
    "mine_smartscript_candidates",
    "format_triage_markdown",
    "format_markdown_summary",
    "run_jev_triage_reflex",
    "main",
]
