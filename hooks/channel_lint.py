#!/usr/bin/env python3
# fractalpus: hook-helper
"""Static AST/source linter for Antigravity hook delivery channels.

Ensures no model-facing PostToolUse advisory hook emits ONLY to Antigravity's
dropped ``PostToolUse`` ``additionalContext`` channel without ALSO routing
through ``PreInvocation`` ``injectSteps`` or persisting a durable notice file
drained by ``PreInvocation``.

Pure Python 3.10+ stdlib only. Safe under ``python -I`` and ``PYTHONPATH=""``.
"""
from __future__ import annotations

FRACTALPUS_HOOK_HELPER = True

import argparse
import ast
import json
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

# Pre-existing live child hooks dispatched through hooks/post_tool_use_dispatcher.py
# (tracked for migration to durable PreInvocation notice delivery).
LEGACY_DISPATCHED_ALLOWLIST: dict[str, str] = {
    "hooks/dogfood_telemetry_hook.py": "dispatched child of hooks/post_tool_use_dispatcher.py",
    "hooks/post_tool_use.py": "dispatched child of hooks/post_tool_use_dispatcher.py",
    "hooks/symbol_guard_hook.py": "dispatched child of hooks/post_tool_use_dispatcher.py",
}

_POST_TOOL_USE_RE = re.compile(r"(?:PostToolUse|post_tool_use|post-tool-use)")
_PRE_INVOCATION_RE = re.compile(r"(?:PreInvocation|pre_invocation|pre-invocation)")
_DURABLE_NOTICE_KEYWORD_RE = re.compile(
    r"(?:"
    r"pending_notice(?:s)?|pending_advisories|pending_advisory|"
    r"pending_inbox|notice_queue|advisory_queue|pending_marker|"
    r"pending_pre_invocation|recheck_queue|drain_pending"
    r")",
    re.IGNORECASE,
)
_WRITE_CALL_NAMES: frozenset[str] = frozenset(
    {
        "write_text",
        "write_bytes",
        "append_jsonl_locked",
        "write_json_atomic",
        "atomic_write_json",
        "atomic_write_text",
        "replace",
        "dump",
    }
)
_INLINE_EXEMPT_RE = re.compile(r"#\s*channel-lint:\s*allow-dropped-post-tool-use\b")


@dataclass(frozen=True)
class Violation:
    file: str
    line: int
    rule: str
    message: str


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _normalize_rel_path(path: Path, repo_root: Path) -> str:
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _iter_hook_files(repo_root: Path, explicit_files: list[str] | None) -> list[Path]:
    if explicit_files:
        out: list[Path] = []
        seen: set[Path] = set()
        for raw in explicit_files:
            candidate = Path(raw)
            if not candidate.is_absolute():
                candidate = (repo_root / candidate)
            if not candidate.is_file() or candidate.suffix != ".py":
                continue
            if "__pycache__" in candidate.parts:
                continue
            if candidate.resolve() == Path(__file__).resolve():
                continue
            resolved = candidate.resolve()
            if resolved not in seen:
                seen.add(resolved)
                out.append(candidate)
        return sorted(out, key=lambda p: p.as_posix())

    hooks_dir = repo_root / "hooks"
    if not hooks_dir.is_dir():
        return []
    self_resolved = Path(__file__).resolve()
    files: list[Path] = []
    for p in sorted(hooks_dir.rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        if p.resolve() == self_resolved:
            continue
        files.append(p)
    return files


def _ast_collect_signals(tree: ast.AST) -> dict[str, Any]:
    additional_context_lines: list[int] = []
    inject_steps_lines: list[int] = []
    has_write_call = False
    has_durable_notice_token = False
    has_post_tool_use_ast = False
    has_pre_invocation_ast = False

    for node in ast.walk(tree):
        # Dict literal keys: {"additionalContext": ...} / {"injectSteps": ...}
        if isinstance(node, ast.Dict):
            for key in node.keys:
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    if key.value == "additionalContext":
                        additional_context_lines.append(key.lineno)
                    elif key.value == "injectSteps":
                        inject_steps_lines.append(key.lineno)

        # Subscript writes: resp["additionalContext"] = ... / resp["injectSteps"] = ...
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant):
                    val = target.slice.value
                    if val == "additionalContext":
                        additional_context_lines.append(target.lineno)
                    elif val == "injectSteps":
                        inject_steps_lines.append(target.lineno)

        # String constants for event/channel names and durable notice tokens
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
            if _POST_TOOL_USE_RE.search(text):
                has_post_tool_use_ast = True
            if _PRE_INVOCATION_RE.search(text):
                has_pre_invocation_ast = True
            if _DURABLE_NOTICE_KEYWORD_RE.search(text):
                has_durable_notice_token = True

        # Function/method definitions mentioning event names
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if _POST_TOOL_USE_RE.search(node.name):
                has_post_tool_use_ast = True
            if _PRE_INVOCATION_RE.search(node.name):
                has_pre_invocation_ast = True
            if _DURABLE_NOTICE_KEYWORD_RE.search(node.name):
                has_durable_notice_token = True

        # Write calls indicating durable file persistence
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr in _WRITE_CALL_NAMES:
                has_write_call = True
            elif isinstance(node.func, ast.Name):
                if node.func.id in _WRITE_CALL_NAMES:
                    has_write_call = True
                elif node.func.id == "open":
                    mode_arg: ast.expr | None = None
                    if len(node.args) >= 2:
                        mode_arg = node.args[1]
                    for kw in node.keywords:
                        if kw.arg == "mode":
                            mode_arg = kw.value
                            break
                    if (
                        isinstance(mode_arg, ast.Constant)
                        and isinstance(mode_arg.value, str)
                        and any(ch in mode_arg.value for ch in ("w", "a", "x", "+"))
                    ):
                        has_write_call = True

    return {
        "additional_context_lines": sorted(set(additional_context_lines)),
        "inject_steps_lines": sorted(set(inject_steps_lines)),
        "has_write_call": has_write_call,
        "has_durable_notice_token": has_durable_notice_token,
        "has_post_tool_use_ast": has_post_tool_use_ast,
        "has_pre_invocation_ast": has_pre_invocation_ast,
    }


def lint_file(path: Path, repo_root: Path) -> list[Violation]:
    rel = _normalize_rel_path(path, repo_root)
    if rel in LEGACY_DISPATCHED_ALLOWLIST:
        return []

    try:
        source = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return [
            Violation(
                file=rel,
                line=1,
                rule="read_error",
                message=f"Could not read file: {exc}",
            )
        ]

    if _INLINE_EXEMPT_RE.search(source):
        return []

    # Fast path: files that never mention additionalContext cannot emit it.
    if "additionalContext" not in source:
        return []

    try:
        tree = ast.parse(source, filename=rel)
    except SyntaxError as exc:
        return [
            Violation(
                file=rel,
                line=int(exc.lineno or 1),
                rule="syntax_error",
                message=f"Could not parse Python source: {exc.msg}",
            )
        ]

    signals = _ast_collect_signals(tree)
    ac_lines: list[int] = signals["additional_context_lines"]
    if not ac_lines:
        return []

    filename_is_post = bool(_POST_TOOL_USE_RE.search(path.name))
    is_post_tool_use_hook = filename_is_post or signals["has_post_tool_use_ast"]
    if not is_post_tool_use_hook:
        return []

    has_pre_invocation_inject = bool(signals["inject_steps_lines"]) and (
        signals["has_pre_invocation_ast"] or bool(_PRE_INVOCATION_RE.search(source))
    )
    has_durable_pending_notice = bool(
        signals["has_write_call"] and signals["has_durable_notice_token"]
    )

    if has_pre_invocation_inject or has_durable_pending_notice:
        return []

    first_line = ac_lines[0]
    lines_desc = ", ".join(str(ln) for ln in ac_lines)
    return [
        Violation(
            file=rel,
            line=first_line,
            rule="dropped_post_tool_use_additional_context",
            message=(
                f"Emits PostToolUse additionalContext (line(s) {lines_desc}) without "
                "routing through PreInvocation injectSteps or persisting a durable "
                "pending notice file drained by PreInvocation."
            ),
        )
    ]


def run_lint(
    repo_root: Path,
    explicit_files: list[str] | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    targets = _iter_hook_files(repo_root, explicit_files)
    violations: list[Violation] = []
    for target in targets:
        violations.extend(lint_file(target, repo_root))
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "passed": len(violations) == 0,
        "checked_files": len(targets),
        "violation_count": len(violations),
        "elapsed_ms": elapsed_ms,
        "violations": [asdict(v) for v in violations],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Static AST/source linter checking that PostToolUse advisory hooks "
            "do not emit ONLY to dropped additionalContext without PreInvocation "
            "injectSteps or durable pending notice persistence."
        )
    )
    parser.add_argument(
        "--files",
        nargs="+",
        default=None,
        help="Optional list of hook files to lint (diff-scoped CI mode).",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Optional repository root directory (defaults to parent of hooks/).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON diagnostics.",
    )
    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root).resolve() if args.repo_root else _default_repo_root()
    report = run_lint(repo_root, explicit_files=args.files)

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        if report["passed"]:
            print(
                f"channel_lint: PASS ({report['checked_files']} file(s) checked "
                f"in {report['elapsed_ms']} ms)"
            )
        else:
            print(
                f"channel_lint: FAIL ({report['violation_count']} violation(s) across "
                f"{report['checked_files']} file(s) in {report['elapsed_ms']} ms)"
            )
            for v in report["violations"]:
                print(f"  {v['file']}:{v['line']} [{v['rule']}] {v['message']}")

    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
