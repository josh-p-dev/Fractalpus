"""Pre-dispatch squad context builder (pure Python 3.10+ stdlib, fail-open).

Resolves owned files and safe repo-relative file mentions under ``repo_root``
within a bounded wall-clock budget (<75ms), extracts compact top-level AST /
signature outlines, and combines them with a task goal excerpt and raw
pre-dispatch sections for ``synthesize_lane_briefing``.
"""
from __future__ import annotations

import ast
from collections.abc import Sequence
from pathlib import Path
import re
import time

_MAX_FILES = 64
_MAX_FILE_BYTES = 131_072
_WALL_BUDGET_S = 0.075
_MAX_PROMPT_EXCERPT_CHARS = 8192
_SUPPORTED_SUFFIXES = frozenset({".py", ".rs", ".blood", ".ts", ".tsx", ".js", ".mjs"})

_PROMPT_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\-])"
    r"((?:[A-Za-z0-9_.-]+[/\\])+[A-Za-z0-9_.-]+\.(?:py|rs|blood|tsx?|m?js))"
    r"(?![A-Za-z0-9_.-])"
)
_RUST_SIG_RE = re.compile(
    r"^(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:fn|struct|enum|trait)\s+[A-Za-z_][A-Za-z0-9_]*[^\n{;]*",
    re.MULTILINE,
)
_BLOOD_SIG_RE = re.compile(
    r"^(?:pub\s+)?(?:fn|struct|enum|effect|type)\s+[A-Za-z_][A-Za-z0-9_]*[^\n{;]*",
    re.MULTILINE,
)
_JS_SIG_RE = re.compile(
    r"^(?:export\s+(?:default\s+)?)?(?:async\s+)?(?:function|class|interface|type)\s+[A-Za-z_$][A-Za-z0-9_$]*[^\n{;]*",
    re.MULTILINE,
)


def _is_within_root(candidate: Path, root_resolved: Path) -> bool:
    try:
        candidate.resolve().relative_to(root_resolved)
        return True
    except (OSError, ValueError):
        return False


def _is_probably_binary(raw: bytes) -> bool:
    return b"\x00" in raw[:1024]


def _format_py_arg(arg: ast.arg) -> str:
    return arg.arg


def _extract_python_signatures(source: str) -> list[str]:
    sigs: list[str] = []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return sigs
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            bases = [ast.unparse(b) for b in node.bases[:3]] if hasattr(ast, "unparse") else []
            base_str = f"({', '.join(bases)})" if bases else ""
            sigs.append(f"class {node.name}{base_str}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            args = [_format_py_arg(a) for a in node.args.args[:6]]
            if len(node.args.args) > 6:
                args.append("...")
            ret = ""
            if node.returns is not None and hasattr(ast, "unparse"):
                try:
                    ret_raw = ast.unparse(node.returns).strip()
                    if ret_raw and len(ret_raw) <= 32:
                        ret = f" -> {ret_raw}"
                except Exception:
                    ret = ""
            sigs.append(f"{prefix} {node.name}({', '.join(args)}){ret}")
    return sigs


def _extract_regex_signatures(source: str, suffix: str) -> list[str]:
    if suffix == ".rs":
        pat = _RUST_SIG_RE
    elif suffix == ".blood":
        pat = _BLOOD_SIG_RE
    else:
        pat = _JS_SIG_RE
    out: list[str] = []
    for match in pat.finditer(source):
        line = " ".join(match.group(0).split()).strip()
        if line:
            out.append(line[:110])
        if len(out) >= 24:
            break
    return out


def _extract_file_signatures(path: Path) -> list[str]:
    try:
        st = path.stat()
        if not path.is_file() or st.st_size == 0 or st.st_size > _MAX_FILE_BYTES:
            return []
        raw = path.read_bytes()
    except OSError:
        return []
    if _is_probably_binary(raw):
        return []
    source = raw.decode("utf-8", errors="replace")
    suffix = path.suffix.lower()
    if suffix == ".py":
        return _extract_python_signatures(source)
    return _extract_regex_signatures(source, suffix)


def _collect_candidate_files(
    root_resolved: Path,
    owned_globs: Sequence[str],
    prompt_text: str,
    deadline: float,
) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> bool:
        if len(found) >= _MAX_FILES or time.monotonic() >= deadline:
            return False
        if p.suffix.lower() not in _SUPPORTED_SUFFIXES:
            return True
        try:
            rp = p.resolve()
        except OSError:
            return True
        if rp in seen or not _is_within_root(rp, root_resolved):
            return True
        try:
            if not rp.is_file():
                return True
        except OSError:
            return True
        seen.add(rp)
        found.append(rp)
        return len(found) < _MAX_FILES

    # 1. Explicit owned_globs
    for raw_glob in owned_globs:
        if len(found) >= _MAX_FILES or time.monotonic() >= deadline:
            break
        glob_str = str(raw_glob or "").strip()
        if not glob_str or Path(glob_str).is_absolute() or ".." in Path(glob_str).parts:
            continue
        norm_glob = glob_str.replace("\\", "/")
        try:
            direct = root_resolved / norm_glob
            if direct.is_file():
                if not _add(direct):
                    break
                continue
        except OSError:
            pass
        try:
            for match in root_resolved.glob(norm_glob):
                if not _add(match):
                    break
        except (OSError, ValueError):
            continue

    # 2. Safe repo-relative paths mentioned in prompt_text
    if prompt_text and len(found) < _MAX_FILES and time.monotonic() < deadline:
        for match in _PROMPT_PATH_RE.finditer(prompt_text):
            if len(found) >= _MAX_FILES or time.monotonic() >= deadline:
                break
            rel_str = match.group(1).replace("\\", "/")
            if rel_str.startswith("/") or ".." in Path(rel_str).parts:
                continue
            cand = root_resolved / rel_str
            if not _add(cand):
                break

    return found


def build_pre_dispatch_squad_context(
    raw_sections_text: str,
    *,
    prompt_text: str = "",
    owned_globs: Sequence[str] = (),
    repo_root: Path | str | None = None,
    max_ast_chars: int = 12000,
) -> str:
    """Build compact enriched context (AST signatures + goal excerpt + raw sections).

    Pure stdlib, strictly bounded (<75ms, <=64 files, inside ``repo_root``), and
    fail-open on all errors.
    """
    try:
        parts: list[str] = []
        ast_budget = max(0, int(max_ast_chars))

        if repo_root is not None and ast_budget > 0 and (owned_globs or prompt_text):
            root_path = Path(repo_root)
            if root_path.is_dir():
                root_resolved = root_path.resolve()
                deadline = time.monotonic() + _WALL_BUDGET_S
                files = _collect_candidate_files(root_resolved, owned_globs, prompt_text, deadline)
                ast_lines: list[str] = []
                used_chars = 0
                for fp in files:
                    if time.monotonic() >= deadline or used_chars >= ast_budget:
                        break
                    sigs = _extract_file_signatures(fp)
                    if not sigs:
                        continue
                    try:
                        rel_display = fp.relative_to(root_resolved).as_posix()
                    except ValueError:
                        rel_display = fp.name
                    block = f"- {rel_display}: " + "; ".join(sigs[:12])
                    remaining = ast_budget - used_chars
                    if remaining <= 0:
                        break
                    if len(block) > remaining:
                        block = block[: max(0, remaining - 3)].rstrip() + "..."
                    if block:
                        ast_lines.append(block)
                        used_chars += len(block) + 1
                if ast_lines:
                    parts.append("### Target File Signatures\n" + "\n".join(ast_lines))

        goal_excerpt = str(prompt_text or "").strip()[:_MAX_PROMPT_EXCERPT_CHARS]
        if goal_excerpt:
            parts.append(f"### Task Goal Excerpt\n{goal_excerpt}")

        raw_cleaned = str(raw_sections_text or "").strip()
        if raw_cleaned:
            parts.append(raw_cleaned)

        return "\n\n".join(parts)
    except Exception:
        return str(raw_sections_text or "")


__all__ = ["build_pre_dispatch_squad_context"]
