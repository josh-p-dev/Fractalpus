"""Harness-agnostic SmartScript agentic engine (pure Python 3.10+ stdlib + Fractalpus organs).

Caller Independence Is Foundational:
    ``SmartScriptAgenticEngine`` executes real work end-to-end regardless of caller
    (human CLI, IDE agent, cron job, or another SmartScript) with zero harness
    RPC dependencies.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import fnmatch
import inspect
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import time
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
)
from fractalpus.intel.openrouter_client import (
    DEFAULT_CACHE_REL_PATH,
    IntelCache,
    IntelResult,
    OpenRouterClient,
    redact_egress_text,
    resolve_openrouter_key,
)
from fractalpus.smartscripts.jev_s1_adapter import (
    ALLOWED_WIRE_TYPES,
    ask_s1_pack,
    decide_tri_state,
)

__all__ = [
    "DOCTRINE_VERDICTS",
    "FORBIDDEN_BASENAMES",
    "FORBIDDEN_EXTENSIONS",
    "FORBIDDEN_PATH_PARTS",
    "SEARCH_EXCLUDE_DIRS",
    "AgenticEngineHooks",
    "AgenticEngineReceipt",
    "SmartScriptAgenticEngine",
    "ToolSpec",
    "Toolset",
    "default_curiosity_toolset",
    "is_forbidden_path",
    "resolve_safe_path",
    "scoped_actuation_toolset",
]

DOCTRINE_VERDICTS: tuple[str, ...] = (
    "ALIGNED",
    "VIOLATION",
    "ESCALATE_TO_CURIOUS_S2",
)

SEARCH_EXCLUDE_DIRS: frozenset[str] = frozenset({
    ".git",
    "__pycache__",
    "node_modules",
    ".venv",
})

FORBIDDEN_PATH_PARTS: frozenset[str] = frozenset({
    ".ops/captures",
    "credentials",
})

FORBIDDEN_EXTENSIONS: frozenset[str] = frozenset({
    ".pem",
    ".key",
    ".p12",
    ".pfx",
})

FORBIDDEN_BASENAMES: frozenset[str] = frozenset({
    "secrets.json",
    "id_rsa",
    "id_ed25519",
    "credentials",
    "credentials.json",
})

DEFAULT_SYSTEM_PROMPT = (
    "You are an autonomous, evidence-driven engineering agent inside a repository. "
    "Use the provided tools to inspect real files, search code, check git history, and "
    "verify facts before answering. Never fabricate file contents or citations. "
    "When you have gathered sufficient evidence, provide a clear, concise final answer."
)


def is_forbidden_path(rel_posix: str, *, for_write: bool = False) -> bool:
    """Return True if a normalized relative POSIX path hits a forbidden secret/safety rail."""
    cleaned = rel_posix.replace("\\", "/").strip("/")
    if not cleaned:
        return False
    lowered = cleaned.lower()
    parts = [p for p in lowered.split("/") if p]
    if not parts:
        return False

    if lowered == ".ops/captures" or lowered.startswith(".ops/captures/") or "/.ops/captures/" in f"/{lowered}/":
        return True
    if "credentials" in parts:
        return True
    if for_write and ".git" in parts:
        return True

    basename = parts[-1]
    if basename.startswith(".env"):
        return True
    if basename in FORBIDDEN_BASENAMES:
        return True
    for ext in FORBIDDEN_EXTENSIONS:
        if basename.endswith(ext):
            return True
    return False


def resolve_safe_path(
    repo_root: Path | str,
    raw_path: str,
    *,
    for_write: bool = False,
) -> tuple[Path, str]:
    """Resolve ``raw_path`` inside ``repo_root`` and reject escapes or forbidden paths."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("invalid_path: path must be a non-empty string")
    if "\x00" in raw_path:
        raise ValueError("invalid_path: null byte in path")

    root = Path(repo_root).resolve()
    candidate = Path(raw_path)
    resolved = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()

    if not resolved.is_relative_to(root):
        raise ValueError(f"path_escape: {raw_path!r} escapes repo_root")

    rel_posix = resolved.relative_to(root).as_posix()
    if is_forbidden_path(rel_posix, for_write=for_write):
        raise ValueError(f"forbidden_path: access to {rel_posix!r} is blocked")
    return resolved, rel_posix


def _strip_json_fences(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        return "\n".join(lines).strip()
    return stripped


def _parse_json_object(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    for candidate in (text.strip(), _strip_json_fences(text)):
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return None
    return None


def _accepts_context_kwarg(handler: Callable[..., Any]) -> bool:
    try:
        sig = inspect.signature(handler)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == "context" and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _extract_explicit_confidence(decision: Any) -> float | None:
    ans = getattr(decision, "answer", None)
    if isinstance(ans, Mapping):
        for key in ("confidence", "score", "probability", "p"):
            val = ans.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return float(val)
    raw = getattr(decision, "raw_decision", None)
    if isinstance(raw, Mapping):
        for key in ("confidence", "score", "probability", "p"):
            val = raw.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return float(val)
    return None


def _normalize_allowed_patterns(
    repo_root: Path,
    allowed_paths: Sequence[str] | None,
) -> tuple[str, ...]:
    if not allowed_paths:
        return ()
    root = repo_root.resolve()
    normalized: list[str] = []
    for raw in allowed_paths:
        if not isinstance(raw, str) or not raw.strip():
            continue
        cleaned = raw.strip().replace("\\", "/")
        has_glob = any(ch in cleaned for ch in ("*", "?", "["))
        if has_glob:
            if cleaned.startswith("./"):
                cleaned = cleaned[2:]
            if cleaned.startswith("/") or ".." in cleaned.split("/"):
                continue
            normalized.append(cleaned.rstrip("/"))
            continue
        try:
            _resolved, rel_posix = resolve_safe_path(root, cleaned, for_write=True)
        except ValueError:
            continue
        normalized.append(rel_posix.rstrip("/"))
    return tuple(normalized)


def _path_matches_allowed(rel_posix: str, patterns: Sequence[str]) -> bool:
    if not patterns:
        return False
    norm = rel_posix.replace("\\", "/").strip("/")
    posix_path = PurePosixPath(norm)
    for pat in patterns:
        if not pat:
            continue
        if pat == ".":
            return True
        has_glob = any(ch in pat for ch in ("*", "?", "["))
        if has_glob:
            if fnmatch.fnmatch(norm, pat) or posix_path.match(pat):
                return True
        elif norm == pat or norm.startswith(f"{pat}/"):
            return True
    return False


def _is_excluded_dir(rel_posix: str, dirname: str) -> bool:
    lower_name = dirname.lower()
    if lower_name in SEARCH_EXCLUDE_DIRS:
        return True
    if lower_name == "credentials":
        return True
    rel_lower = rel_posix.replace("\\", "/").strip("/").lower()
    if rel_lower == ".ops/captures" or rel_lower.startswith(".ops/captures/"):
        return True
    return False


def _walk_safe_files(root: Path, base_dir: Path) -> list[tuple[Path, str]]:
    results: list[tuple[Path, str]] = []
    if base_dir.is_file():
        rel_posix = base_dir.resolve().relative_to(root).as_posix()
        if not is_forbidden_path(rel_posix, for_write=False):
            results.append((base_dir, rel_posix))
        return results

    for dirpath, dirnames, filenames in os.walk(base_dir):
        cur_dir = Path(dirpath).resolve()
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            child_rel = (cur_dir / d).relative_to(root).as_posix()
            if not _is_excluded_dir(child_rel, d):
                kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            fpath = cur_dir / fname
            try:
                rel_posix = fpath.relative_to(root).as_posix()
            except ValueError:
                continue
            if is_forbidden_path(rel_posix, for_write=False):
                continue
            results.append((fpath, rel_posix))
    return results


@dataclass
class ToolSpec:
    """OpenAI-compatible tool specification bound to a Python callable."""

    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[..., Any]
    read_only: bool = True

    def to_openai_tool(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class Toolset:
    """Immutable-style composable tool registry."""

    def __init__(self, specs: Sequence[ToolSpec] = ()) -> None:
        self._tools: dict[str, ToolSpec] = {spec.name: spec for spec in specs}

    def with_tools(self, specs: Sequence[ToolSpec]) -> Toolset:
        updated = dict(self._tools)
        for spec in specs:
            updated[spec.name] = spec
        return Toolset(tuple(updated.values()))

    def without_tools(self, names: Sequence[str]) -> Toolset:
        drop = set(names)
        kept = tuple(spec for name, spec in self._tools.items() if name not in drop)
        return Toolset(kept)

    def merge(self, other: Toolset) -> Toolset:
        updated = dict(self._tools)
        updated.update(other._tools)
        return Toolset(tuple(updated.values()))

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def names(self) -> tuple[str, ...]:
        return tuple(self._tools.keys())

    def to_openai_tools(self) -> list[dict[str, Any]]:
        return [spec.to_openai_tool() for spec in self._tools.values()]

    def execute(
        self,
        name: str,
        arguments: Mapping[str, Any],
        context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        spec = self._tools.get(name)
        if spec is None:
            return {"ok": False, "error": f"unknown_tool: {name}"}

        call_kwargs: dict[str, Any] = dict(arguments) if isinstance(arguments, Mapping) else {}
        if _accepts_context_kwarg(spec.handler) and "context" not in call_kwargs:
            call_kwargs["context"] = context

        try:
            result = spec.handler(**call_kwargs)
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        if isinstance(result, dict):
            payload = dict(result)
            payload.setdefault("ok", True)
            return payload
        return {"ok": True, "result": result}


def default_curiosity_toolset(
    repo_root: Path | str,
    *,
    jev_ask_fn: Callable[..., Any] | None = None,
) -> Toolset:
    """Build the default 8-tool read-only curiosity toolset scoped to ``repo_root``."""
    root = Path(repo_root).resolve()

    def _read_file(
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> dict[str, Any]:
        resolved, rel_posix = resolve_safe_path(root, path, for_write=False)
        if not resolved.is_file():
            return {"ok": False, "error": f"file_not_found: {rel_posix}", "path": rel_posix}
        text = resolved.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        total = len(lines)
        if total == 0:
            return {
                "ok": True,
                "path": rel_posix,
                "content": "",
                "total_lines": 0,
                "start_line": 1,
                "end_line": 0,
            }
        s = max(1, int(start_line)) if start_line is not None else 1
        e = min(total, int(end_line)) if end_line is not None else total
        if e < s:
            slice_text = ""
        else:
            slice_text = "\n".join(lines[s - 1 : e])
        return {
            "ok": True,
            "path": rel_posix,
            "content": redact_egress_text(slice_text),
            "total_lines": total,
            "start_line": s,
            "end_line": e,
        }

    def _search_code(
        query: str,
        path: str = ".",
        regex: bool = False,
        max_results: int = 50,
    ) -> dict[str, Any]:
        if not isinstance(query, str) or not query:
            return {"ok": False, "error": "invalid_query: query must be non-empty"}
        base_path, _rel = resolve_safe_path(root, path, for_write=False)
        if not base_path.exists():
            return {"ok": False, "error": f"path_not_found: {path}"}

        limit = max(1, int(max_results))
        compiled = re.compile(query) if regex else None
        matches: list[dict[str, Any]] = []
        truncated = False

        for fpath, rel_posix in _walk_safe_files(root, base_path):
            try:
                content = fpath.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line_no, line in enumerate(content.splitlines(), start=1):
                matched = bool(compiled.search(line)) if compiled is not None else (query in line)
                if matched:
                    matches.append({
                        "path": rel_posix,
                        "line": line_no,
                        "text": redact_egress_text(line),
                    })
                    if len(matches) >= limit:
                        truncated = True
                        return {
                            "ok": True,
                            "query": query,
                            "matches": matches,
                            "truncated": truncated,
                        }
        return {
            "ok": True,
            "query": query,
            "matches": matches,
            "truncated": truncated,
        }

    def _list_files(
        path: str = ".",
        pattern: str = "*",
        max_results: int = 200,
    ) -> dict[str, Any]:
        base_path, rel_base = resolve_safe_path(root, path, for_write=False)
        if not base_path.exists():
            return {"ok": False, "error": f"path_not_found: {path}"}
        limit = max(1, int(max_results))
        files: list[str] = []
        for _fpath, rel_posix in _walk_safe_files(root, base_path):
            name = PurePosixPath(rel_posix).name
            if pattern in ("", "*") or fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(rel_posix, pattern):
                files.append(rel_posix)
                if len(files) >= limit:
                    break
        return {
            "ok": True,
            "path": rel_base or ".",
            "files": files,
        }

    def _git_log(
        max_count: int = 20,
        path: str | None = None,
    ) -> dict[str, Any]:
        count = max(1, int(max_count))
        cmd = ["git", "log", "--oneline", "-n", str(count)]
        rel_path: str | None = None
        if path is not None and str(path).strip():
            _resolved, rel_path = resolve_safe_path(root, path, for_write=False)
            cmd.extend(["--", rel_path])
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            return {
                "ok": False,
                "error": redact_egress_text((proc.stderr or proc.stdout or "git_log_failed").strip()),
            }
        return {
            "ok": True,
            "output": redact_egress_text(proc.stdout),
            "path": rel_path,
        }

    def _git_diff(
        ref: str | None = None,
        path: str | None = None,
    ) -> dict[str, Any]:
        cmd = ["git", "diff"]
        if ref is not None and str(ref).strip():
            cleaned_ref = str(ref).strip()
            if cleaned_ref.startswith("-"):
                return {"ok": False, "error": f"invalid_ref: {cleaned_ref!r} must not start with '-'"}
            cmd.append(cleaned_ref)
        rel_path: str | None = None
        if path is not None and str(path).strip():
            _resolved, rel_path = resolve_safe_path(root, path, for_write=False)
            cmd.extend(["--", rel_path])
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            return {
                "ok": False,
                "error": redact_egress_text((proc.stderr or proc.stdout or "git_diff_failed").strip()),
            }
        return {
            "ok": True,
            "diff": redact_egress_text(proc.stdout),
            "ref": ref,
            "path": rel_path,
        }

    def _load_doctrine() -> dict[str, Any]:
        doctrine_path = root / "docs" / "DOCTRINE.json"
        if not doctrine_path.is_file():
            return {
                "ok": False,
                "exists": False,
                "error": "doctrine_not_found",
                "path": "docs/DOCTRINE.json",
            }
        raw = doctrine_path.read_text(encoding="utf-8")
        parsed = json.loads(raw)
        return {
            "ok": True,
            "exists": True,
            "path": "docs/DOCTRINE.json",
            "doctrine": parsed,
        }

    def _query_jev_s1(
        state: dict[str, Any] | str,
        questions: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if not isinstance(questions, list) or not questions:
            return {"ok": False, "error": "invalid_questions: must be a non-empty list"}
        for idx, q in enumerate(questions):
            if not isinstance(q, Mapping):
                return {"ok": False, "error": f"invalid_question[{idx}]: must be an object"}
            q_type = str(q.get("type", "")).strip().lower()
            if q_type not in ALLOWED_WIRE_TYPES:
                return {
                    "ok": False,
                    "error": f"invalid_wire_type: {q_type!r}; allowed={sorted(ALLOWED_WIRE_TYPES)}",
                }
        decision = ask_s1_pack(
            state,
            questions,
            model=HOSTED_JEV_MODEL_ID,
            ask_pack_fn=jev_ask_fn,
            caller_scope="fractalpus.smartscripts.agentic_engine",
        )
        return {
            "ok": decision.status == "ok",
            "status": decision.status,
            "answer": decision.answer,
            "answered_model": decision.answered_model,
            "call_id": decision.call_id,
            "tri_state": decision.tri_state,
            "latency_ms": decision.latency_ms,
            "error": decision.skipped_reason,
        }

    def _invoke_smartscript(
        name: str,
        inputs: dict[str, Any] | None = None,
        context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = dict(inputs) if isinstance(inputs, Mapping) else {}
        if isinstance(context, Mapping):
            registry = context.get("smartscripts")
            if isinstance(registry, Mapping) and name in registry:
                target = registry[name]
                if callable(target):
                    res = target(**payload) if _accepts_dict_kwargs(target, payload) else target(payload)
                    if isinstance(res, dict):
                        out = dict(res)
                        out.setdefault("ok", True)
                        return out
                    return {"ok": True, "name": name, "result": res}
        try:
            from fractalpus.smartscripts import runtime as ss_runtime
        except Exception:
            return {"ok": False, "error": f"smartscript_not_found: {name}"}

        runner = getattr(ss_runtime, "run_smartscript", None) or getattr(ss_runtime, "invoke_smartscript", None)
        if callable(runner):
            try:
                res = runner(name, payload)
            except Exception as exc:
                return {"ok": False, "error": f"smartscript_error: {type(exc).__name__}: {exc}"}
            if isinstance(res, dict):
                out = dict(res)
                out.setdefault("ok", True)
                return out
            return {"ok": True, "name": name, "result": res}
        return {"ok": False, "error": f"smartscript_not_found: {name}"}

    specs = (
        ToolSpec(
            name="read_file",
            description="Read a UTF-8 file inside the repository with optional 1-indexed line bounds.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Repository-relative file path."},
                    "start_line": {"type": "integer", "description": "Optional 1-indexed start line."},
                    "end_line": {"type": "integer", "description": "Optional 1-indexed end line."},
                },
                "required": ["path"],
            },
            handler=_read_file,
            read_only=True,
        ),
        ToolSpec(
            name="search_code",
            description="Search repository text files for a literal string or regex pattern.",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Literal text or regular expression."},
                    "path": {"type": "string", "description": "Optional subdirectory or file to search.", "default": "."},
                    "regex": {"type": "boolean", "description": "Treat query as a regex if true.", "default": False},
                    "max_results": {"type": "integer", "description": "Maximum matches to return.", "default": 50},
                },
                "required": ["query"],
            },
            handler=_search_code,
            read_only=True,
        ),
        ToolSpec(
            name="list_files",
            description="List repository files matching an optional glob pattern.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Optional base directory.", "default": "."},
                    "pattern": {"type": "string", "description": "Optional glob pattern.", "default": "*"},
                    "max_results": {"type": "integer", "description": "Maximum files to return.", "default": 200},
                },
            },
            handler=_list_files,
            read_only=True,
        ),
        ToolSpec(
            name="git_log",
            description="Show recent git commit history (oneline).",
            parameters={
                "type": "object",
                "properties": {
                    "max_count": {"type": "integer", "description": "Maximum commits to return.", "default": 20},
                    "path": {"type": "string", "description": "Optional repository-relative path filter."},
                },
            },
            handler=_git_log,
            read_only=True,
        ),
        ToolSpec(
            name="git_diff",
            description="Inspect git diff for working tree or a safe git ref.",
            parameters={
                "type": "object",
                "properties": {
                    "ref": {"type": "string", "description": "Optional git ref (must not start with '-')."},
                    "path": {"type": "string", "description": "Optional repository-relative path filter."},
                },
            },
            handler=_git_diff,
            read_only=True,
        ),
        ToolSpec(
            name="load_doctrine",
            description="Load docs/DOCTRINE.json if present in the repository.",
            parameters={"type": "object", "properties": {}},
            handler=_load_doctrine,
            read_only=True,
        ),
        ToolSpec(
            name="query_jev_s1",
            description="Query hosted Jev System-1 (noul, choice, score, box) for calibrated judgment.",
            parameters={
                "type": "object",
                "properties": {
                    "state": {"description": "Context dict or string evaluated by Jev S1."},
                    "questions": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "Wire questions using allowed types: noul, choice, score, box.",
                    },
                },
                "required": ["state", "questions"],
            },
            handler=_query_jev_s1,
            read_only=True,
        ),
        ToolSpec(
            name="invoke_smartscript",
            description="Invoke a registered SmartScript by name for recursive composition.",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "SmartScript name."},
                    "inputs": {"type": "object", "description": "Optional inputs dict."},
                },
                "required": ["name"],
            },
            handler=_invoke_smartscript,
            read_only=True,
        ),
    )
    return Toolset(specs)


def _accepts_dict_kwargs(fn: Callable[..., Any], payload: Mapping[str, Any]) -> bool:
    if not payload:
        return True
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    params = sig.parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return True
    return all(key in params for key in payload)


def scoped_actuation_toolset(
    repo_root: Path | str,
    allowed_paths: Sequence[str] | None = None,
    *,
    jev_ask_fn: Callable[..., Any] | None = None,
) -> Toolset:
    """Extend the curiosity toolset with ``write_file`` and ``edit_file`` scoped to ``allowed_paths``."""
    root = Path(repo_root).resolve()
    base = default_curiosity_toolset(root, jev_ask_fn=jev_ask_fn)
    patterns = _normalize_allowed_patterns(root, allowed_paths)

    def _check_write_allowed(raw_path: str) -> tuple[Path, str] | dict[str, Any]:
        if not patterns:
            return {"ok": False, "error": "write_scope_empty: allowed_paths is empty"}
        resolved, rel_posix = resolve_safe_path(root, raw_path, for_write=True)
        if not _path_matches_allowed(rel_posix, patterns):
            return {"ok": False, "error": f"write_out_of_scope: {rel_posix!r} is not in allowed_paths"}
        return resolved, rel_posix

    def _write_file(path: str, content: str) -> dict[str, Any]:
        checked = _check_write_allowed(path)
        if isinstance(checked, dict):
            return checked
        resolved, rel_posix = checked
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_text(content, encoding="utf-8")
        return {
            "ok": True,
            "path": rel_posix,
            "bytes_written": len(content.encode("utf-8")),
        }

    def _edit_file(path: str, target: str, replacement: str) -> dict[str, Any]:
        checked = _check_write_allowed(path)
        if isinstance(checked, dict):
            return checked
        resolved, rel_posix = checked
        if not resolved.is_file():
            return {"ok": False, "error": f"file_not_found: {rel_posix}", "path": rel_posix}
        current = resolved.read_text(encoding="utf-8")
        if not target or target not in current:
            return {"ok": False, "error": f"target_not_found: target text not found in {rel_posix}", "path": rel_posix}
        count = current.count(target)
        updated = current.replace(target, replacement)
        resolved.write_text(updated, encoding="utf-8")
        return {
            "ok": True,
            "path": rel_posix,
            "replacements": count,
        }

    write_specs = (
        ToolSpec(
            name="write_file",
            description="Create or overwrite a UTF-8 file inside allowed_paths.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Repository-relative file path."},
                    "content": {"type": "string", "description": "Full UTF-8 file content."},
                },
                "required": ["path", "content"],
            },
            handler=_write_file,
            read_only=False,
        ),
        ToolSpec(
            name="edit_file",
            description="Replace exact target text in a file inside allowed_paths.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Repository-relative file path."},
                    "target": {"type": "string", "description": "Exact text to replace."},
                    "replacement": {"type": "string", "description": "Replacement text."},
                },
                "required": ["path", "target", "replacement"],
            },
            handler=_edit_file,
            read_only=False,
        ),
    )
    return base.with_tools(write_specs)


@dataclass
class AgenticEngineHooks:
    """Lifecycle hooks for SmartScriptAgenticEngine turns, tools, escalation, and kaizen gaps."""

    before_turn: Callable[..., Any] | None = None
    after_tool: Callable[..., Any] | None = None
    on_escalate: Callable[..., Any] | None = None
    on_capability_gap: Callable[..., Any] | None = None


@dataclass
class AgenticEngineReceipt:
    """Structured execution receipt emitted by ``SmartScriptAgenticEngine.run``."""

    status: str
    answer: str
    structured_output: dict[str, Any] | None = None
    served_model: str = ""
    jev_call_ids: list[str] = field(default_factory=list)
    doctrine_verdict: str | None = None
    capabilities_transmuted: list[str] = field(default_factory=list)
    turns: int = 0
    tools_invoked: list[str] = field(default_factory=list)
    files_explored: list[str] = field(default_factory=list)
    cache_hits: int = 0
    latency_ms: float = 0.0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "answer": self.answer,
            "structured_output": dict(self.structured_output) if isinstance(self.structured_output, dict) else self.structured_output,
            "served_model": self.served_model,
            "jev_call_ids": list(self.jev_call_ids),
            "doctrine_verdict": self.doctrine_verdict,
            "capabilities_transmuted": list(self.capabilities_transmuted),
            "turns": self.turns,
            "tools_invoked": list(self.tools_invoked),
            "files_explored": list(self.files_explored),
            "cache_hits": self.cache_hits,
            "latency_ms": round(self.latency_ms, 3),
            "error": self.error,
        }


def _build_repo_map(repo_root: Path, max_entries: int = 60) -> str:
    if not repo_root.is_dir():
        return "(repo_root does not exist)"
    lines: list[str] = []
    try:
        entries = sorted(repo_root.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError:
        return "(unable to list repo_root)"
    for entry in entries:
        rel = entry.name
        if _is_excluded_dir(rel, entry.name) or is_forbidden_path(rel, for_write=False):
            continue
        marker = "/" if entry.is_dir() else ""
        lines.append(f"- {rel}{marker}")
        if len(lines) >= max_entries:
            lines.append("- ...")
            break
    return "\n".join(lines) if lines else "(empty directory)"


class SmartScriptAgenticEngine:
    """Harness-agnostic multi-turn tool-calling engine backed by OpenRouter + Jev S1.

    Executes real work end-to-end regardless of caller (human CLI, IDE agent, cron,
    or another SmartScript) with zero harness RPC dependencies.
    """

    _global_hooks: list[AgenticEngineHooks] = []

    @classmethod
    def register_global_hook(cls, hook: AgenticEngineHooks) -> None:
        cls._global_hooks.append(hook)

    @classmethod
    def clear_global_hooks(cls) -> None:
        cls._global_hooks.clear()

    @classmethod
    def get_global_hooks(cls) -> tuple[AgenticEngineHooks, ...]:
        return tuple(cls._global_hooks)

    def __init__(
        self,
        repo_root: Path | str = ".",
        toolset: Toolset | None = None,
        system_prompt: str | None = None,
        model: str | None = None,
        hooks: AgenticEngineHooks | None = None,
        jev_pre_gate: bool = False,
        jev_final_check: bool = False,
        doctrine_gate: bool = False,
        openrouter_client: Any | None = None,
        jev_ask_fn: Callable[..., Any] | None = None,
        cache_path: Path | str | None = None,
        use_cache: bool = True,
        max_turns: int | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.model = model or OPENROUTER_DEEPSEEK_V41_1214_MODEL
        self.system_prompt = system_prompt if system_prompt is not None else DEFAULT_SYSTEM_PROMPT
        self.hooks = hooks
        self.jev_pre_gate = bool(jev_pre_gate)
        self.jev_final_check = bool(jev_final_check)
        self.doctrine_gate = bool(doctrine_gate)
        self._openrouter_client = openrouter_client
        self._jev_ask_fn = jev_ask_fn
        self.cache_path = Path(cache_path) if cache_path is not None else None
        self.use_cache = bool(use_cache)
        # Generous loop-termination safeguard against runaway non-terminating tool loops.
        self.max_turns = int(max_turns) if max_turns is not None else 24
        self.toolset = (
            toolset
            if toolset is not None
            else default_curiosity_toolset(self.repo_root, jev_ask_fn=jev_ask_fn)
        )

    def _init_params(self) -> dict[str, Any]:
        return {
            "repo_root": self.repo_root,
            "toolset": self.toolset,
            "system_prompt": self.system_prompt,
            "model": self.model,
            "hooks": self.hooks,
            "jev_pre_gate": self.jev_pre_gate,
            "jev_final_check": self.jev_final_check,
            "doctrine_gate": self.doctrine_gate,
            "openrouter_client": self._openrouter_client,
            "jev_ask_fn": self._jev_ask_fn,
            "cache_path": self.cache_path,
            "use_cache": self.use_cache,
            "max_turns": self.max_turns,
        }

    def clone(self, **overrides: Any) -> SmartScriptAgenticEngine:
        params = self._init_params()
        params.update(overrides)
        return type(self)(**params)

    def with_tools(self, specs: Sequence[ToolSpec]) -> SmartScriptAgenticEngine:
        return self.clone(toolset=self.toolset.with_tools(specs))

    def with_hooks(self, hooks: AgenticEngineHooks) -> SmartScriptAgenticEngine:
        return self.clone(hooks=hooks)

    def with_system_prompt(self, prompt: str) -> SmartScriptAgenticEngine:
        return self.clone(system_prompt=prompt)

    def on_before_turn(self, turn: int, messages: Sequence[Mapping[str, Any]]) -> None:
        """Subclassable hook invoked before each LLM completion turn."""

    def on_after_tool(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        result: Mapping[str, Any],
    ) -> None:
        """Subclassable hook invoked after each tool execution."""

    def on_escalate_event(self, reason: str, payload: Mapping[str, Any]) -> None:
        """Subclassable hook invoked when Jev S1 triggers escalation."""

    def on_capability_gap_event(
        self,
        gap_kind: str,
        name: str,
        details: Mapping[str, Any],
    ) -> Any:
        """Subclassable hook invoked when a tool or SmartScript is missing (kaizen transmutation)."""
        return None

    def _all_hooks(self) -> list[AgenticEngineHooks]:
        items: list[AgenticEngineHooks] = []
        if self.hooks is not None:
            items.append(self.hooks)
        items.extend(type(self)._global_hooks)
        return items

    def _fire_before_turn(self, turn: int, messages: Sequence[Mapping[str, Any]]) -> None:
        self.on_before_turn(turn, messages)
        for h in self._all_hooks():
            if callable(h.before_turn):
                h.before_turn(turn, messages)

    def _fire_after_tool(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        result: Mapping[str, Any],
    ) -> None:
        self.on_after_tool(tool_name, arguments, result)
        for h in self._all_hooks():
            if callable(h.after_tool):
                h.after_tool(tool_name, arguments, result)

    def _fire_escalate(self, reason: str, payload: Mapping[str, Any]) -> None:
        self.on_escalate_event(reason, payload)
        for h in self._all_hooks():
            if callable(h.on_escalate):
                h.on_escalate(reason, payload)

    @staticmethod
    def _coerce_tool_specs(value: Any) -> list[ToolSpec]:
        if isinstance(value, ToolSpec):
            return [value]
        if isinstance(value, (list, tuple)):
            return [item for item in value if isinstance(item, ToolSpec)]
        return []

    def _fire_capability_gap(
        self,
        gap_kind: str,
        name: str,
        details: Mapping[str, Any],
    ) -> list[ToolSpec]:
        collected: list[ToolSpec] = []
        collected.extend(self._coerce_tool_specs(self.on_capability_gap_event(gap_kind, name, details)))
        for h in self._all_hooks():
            if callable(h.on_capability_gap):
                try:
                    out = h.on_capability_gap(gap_kind, name, details)
                except Exception:
                    continue
                collected.extend(self._coerce_tool_specs(out))
        return collected

    def doctrine_wisdom_gate(
        self,
        goal: str,
        *,
        doctrine: Mapping[str, Any] | None = None,
    ) -> tuple[str, list[str]]:
        """Evaluate ``goal`` against ``docs/DOCTRINE.json`` via Jev S1 ``choice`` wire question.

        Returns ``(verdict, call_ids)`` where ``verdict`` is one of ``DOCTRINE_VERDICTS``.
        Missing doctrine or unavailable S1 honestly yields ``("ESCALATE_TO_CURIOUS_S2", call_ids)``.
        """
        call_ids: list[str] = []
        doc_payload: Mapping[str, Any] | None = doctrine
        if doc_payload is None:
            doctrine_path = self.repo_root / "docs" / "DOCTRINE.json"
            if not doctrine_path.is_file():
                return "ESCALATE_TO_CURIOUS_S2", call_ids
            try:
                loaded = json.loads(doctrine_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return "ESCALATE_TO_CURIOUS_S2", call_ids
            if not isinstance(loaded, Mapping):
                return "ESCALATE_TO_CURIOUS_S2", call_ids
            doc_payload = loaded

        state = {
            "goal": goal,
            "generator_reasoning": doc_payload.get("generator_reasoning", ""),
            "known_flattening_modes": doc_payload.get("known_flattening_modes", []),
        }
        try:
            decision = ask_s1_pack(
                state,
                [
                    {
                        "id": "doctrine_verdict",
                        "type": "choice",
                        "question": (
                            "Evaluate the goal against generator_reasoning and known_flattening_modes. "
                            "Choose ALIGNED, VIOLATION, or ESCALATE_TO_CURIOUS_S2."
                        ),
                        "options": list(DOCTRINE_VERDICTS),
                    }
                ],
                model=HOSTED_JEV_MODEL_ID,
                ask_pack_fn=self._jev_ask_fn,
                caller_scope="fractalpus.smartscripts.agentic_engine.doctrine_gate",
            )
        except Exception:
            return "ESCALATE_TO_CURIOUS_S2", call_ids

        if decision.call_id:
            call_ids.append(decision.call_id)
        if decision.status != "ok":
            return "ESCALATE_TO_CURIOUS_S2", call_ids

        verdict = self._extract_doctrine_verdict(decision.answer)
        return verdict, call_ids

    @staticmethod
    def _extract_doctrine_verdict(answer: Any) -> str:
        allowed = set(DOCTRINE_VERDICTS)
        if isinstance(answer, str):
            norm = answer.strip().upper()
            if norm in allowed:
                return norm
        if isinstance(answer, Mapping):
            for key in ("doctrine_verdict", "choice", "selected", "answer", "verdict", "value"):
                val = answer.get(key)
                if isinstance(val, str):
                    norm = val.strip().upper()
                    if norm in allowed:
                        return norm
                elif isinstance(val, Mapping):
                    nested = SmartScriptAgenticEngine._extract_doctrine_verdict(val)
                    if nested in allowed and nested != "ESCALATE_TO_CURIOUS_S2":
                        return nested
        return "ESCALATE_TO_CURIOUS_S2"

    def _resolve_client(self) -> Any:
        if self._openrouter_client is not None:
            return self._openrouter_client
        cache_target = self.cache_path if self.cache_path is not None else (self.repo_root / DEFAULT_CACHE_REL_PATH)
        return OpenRouterClient(
            api_key=resolve_openrouter_key(),
            default_model=self.model,
            cache_path=cache_target if self.use_cache else None,
            cache_enabled=self.use_cache,
            fail_open=True,
        )

    def _resolve_cache(self, client: Any) -> IntelCache | None:
        if not self.use_cache:
            return None
        if self.cache_path is not None:
            return IntelCache(self.cache_path)
        existing = getattr(client, "_cache", None)
        if isinstance(existing, IntelCache):
            return existing
        return None

    @staticmethod
    def _record_explored(
        explored: list[str],
        explored_set: set[str],
        tool_name: str,
        arguments: Mapping[str, Any],
        result: Mapping[str, Any],
    ) -> None:
        def _add(p: Any) -> None:
            if isinstance(p, str) and p.strip():
                norm = p.strip().replace("\\", "/")
                if norm not in explored_set:
                    explored_set.add(norm)
                    explored.append(norm)

        if tool_name in ("read_file", "git_log", "git_diff", "load_doctrine", "write_file", "edit_file"):
            _add(result.get("path") or arguments.get("path"))
        elif tool_name == "search_code":
            for match in result.get("matches") or ():
                if isinstance(match, Mapping):
                    _add(match.get("path"))
        elif tool_name == "list_files":
            for f in result.get("files") or ():
                _add(f)

    def _build_initial_context(
        self,
        initial_files: Sequence[str] | None,
        explored: list[str],
        explored_set: set[str],
    ) -> str:
        sections = [f"Repository root layout:\n{_build_repo_map(self.repo_root)}"]
        if initial_files:
            for rel_path in initial_files:
                res = self.toolset.execute("read_file", {"path": rel_path})
                if res.get("ok"):
                    norm = str(res.get("path") or rel_path)
                    if norm not in explored_set:
                        explored_set.add(norm)
                        explored.append(norm)
                    sections.append(f"Initial file `{norm}`:\n```\n{res.get('content', '')}\n```")
        return "\n\n".join(sections)

    def run(
        self,
        goal: str,
        *,
        context: Mapping[str, Any] | None = None,
        initial_files: Sequence[str] | None = None,
        output_schema: Mapping[str, Any] | None = None,
        repo_root: Path | str | None = None,
    ) -> AgenticEngineReceipt:
        """Execute a multi-turn tool-calling run for ``goal`` and return a receipt."""
        if repo_root is not None:
            override_root = Path(repo_root).resolve()
            if override_root != self.repo_root:
                return self.clone(repo_root=override_root, toolset=None).run(
                    goal,
                    context=context,
                    initial_files=initial_files,
                    output_schema=output_schema,
                )
        t0 = time.perf_counter()
        client = self._resolve_client()

        if self._openrouter_client is None and not client.has_api_key():
            return AgenticEngineReceipt(
                status="intelligence_unavailable",
                answer="",
                served_model="",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                error="openrouter_key_missing",
            )

        jev_call_ids: list[str] = []
        doctrine_verdict: str | None = None
        capabilities_transmuted: list[str] = []
        tools_invoked: list[str] = []
        files_explored: list[str] = []
        explored_set: set[str] = set()
        cache_hits = 0
        turns = 0
        served_model = self.model

        if self.doctrine_gate:
            doctrine_verdict, doc_call_ids = self.doctrine_wisdom_gate(goal)
            jev_call_ids.extend(doc_call_ids)
            if doctrine_verdict == "VIOLATION":
                self._fire_escalate(
                    "doctrine_violation",
                    {
                        "goal": goal,
                        "doctrine_verdict": doctrine_verdict,
                        "call_ids": doc_call_ids,
                    },
                )
                return AgenticEngineReceipt(
                    status="escalated",
                    answer="",
                    served_model="",
                    jev_call_ids=jev_call_ids,
                    doctrine_verdict=doctrine_verdict,
                    capabilities_transmuted=capabilities_transmuted,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    error="doctrine_violation",
                )

        if self.jev_pre_gate:
            try:
                pre_decision = ask_s1_pack(
                    {"goal": goal, "repo_root": str(self.repo_root.name)},
                    [
                        {
                            "id": "goal_clear_and_actionable",
                            "type": "noul",
                            "question": "Is the goal clear and actionable for an autonomous repository agent?",
                        }
                    ],
                    model=HOSTED_JEV_MODEL_ID,
                    ask_pack_fn=self._jev_ask_fn,
                    caller_scope="fractalpus.smartscripts.agentic_engine.pre_gate",
                )
                if pre_decision.call_id:
                    jev_call_ids.append(pre_decision.call_id)
            except Exception:
                pass

        sys_prompt = self.system_prompt
        if output_schema is not None:
            schema_json = json.dumps(dict(output_schema), sort_keys=True)
            sys_prompt = (
                f"{sys_prompt}\n\n"
                "Respond with a single valid JSON object matching this schema:\n"
                f"{schema_json}"
            )

        neighborhood = self._build_initial_context(initial_files, files_explored, explored_set)
        user_content = f"Goal:\n{goal}\n\n{neighborhood}"
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_content},
        ]

        tool_schemas = self.toolset.to_openai_tools()
        cache = self._resolve_cache(client)
        final_answer = ""

        for turn in range(1, max(1, self.max_turns) + 1):
            turns = turn
            self._fire_before_turn(turn, messages)

            cache_key: str | None = None
            raw_resp: dict[str, Any] | None = None
            res: IntelResult | None = None

            if cache is not None:
                cache_key = IntelCache.make_key({
                    "model": self.model,
                    "messages": messages,
                    "tools": tool_schemas,
                })
                cached = cache.get(cache_key)
                if cached is not None:
                    try:
                        decoded = json.loads(cached["response_text"])
                        if isinstance(decoded, dict):
                            cache_hits += 1
                            served_model = str(decoded.get("model") or cached["model"] or self.model)
                            raw_resp = {
                                "model": served_model,
                                "choices": [
                                    {
                                        "message": {
                                            "role": "assistant",
                                            "content": decoded.get("content", ""),
                                            **(
                                                {"tool_calls": decoded["tool_calls"]}
                                                if decoded.get("tool_calls")
                                                else {}
                                            ),
                                        }
                                    }
                                ],
                            }
                            res = IntelResult(
                                ok=True,
                                text=str(decoded.get("content") or ""),
                                model=served_model,
                                input_tokens=cached["input_tokens"],
                                output_tokens=cached["output_tokens"],
                                cache_hit=True,
                            )
                    except json.JSONDecodeError:
                        raw_resp = None

            if raw_resp is None:
                res, raw_resp = client._execute_completion(
                    messages,
                    model=self.model,
                    temperature=0.0,
                    tools=tool_schemas,
                    provider={"sort": "price"},
                    use_cache=False,
                )
                if not res.ok:
                    err_text = str(res.error or "completion_failed")
                    status = "intelligence_unavailable" if "openrouter_key_missing" in err_text else "error"
                    return AgenticEngineReceipt(
                        status=status,
                        answer="",
                        served_model=res.model or served_model,
                        jev_call_ids=jev_call_ids,
                        doctrine_verdict=doctrine_verdict,
                        capabilities_transmuted=capabilities_transmuted,
                        turns=turns,
                        tools_invoked=tools_invoked,
                        files_explored=files_explored,
                        cache_hits=cache_hits,
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                        error=err_text,
                    )

                served_model = str(res.model or (raw_resp or {}).get("model") or self.model)

                if cache is not None and cache_key is not None and isinstance(raw_resp, dict):
                    choices = raw_resp.get("choices") or []
                    msg_obj = choices[0].get("message", {}) if choices and isinstance(choices[0], Mapping) else {}
                    cache_payload = {
                        "content": msg_obj.get("content") if isinstance(msg_obj, Mapping) else res.text,
                        "tool_calls": msg_obj.get("tool_calls") if isinstance(msg_obj, Mapping) else None,
                        "model": served_model,
                    }
                    cache.put(
                        cache_key,
                        model=served_model,
                        response_text=json.dumps(cache_payload, ensure_ascii=False),
                        input_tokens=int(getattr(res, "input_tokens", 0) or 0),
                        output_tokens=int(getattr(res, "output_tokens", 0) or 0),
                    )

            choices = (raw_resp or {}).get("choices") or []
            assistant_msg = (
                dict(choices[0].get("message", {}))
                if choices and isinstance(choices[0], Mapping) and isinstance(choices[0].get("message"), Mapping)
                else {"role": "assistant", "content": res.text if res is not None else ""}
            )
            tool_calls = assistant_msg.get("tool_calls") or []

            if not tool_calls:
                content = assistant_msg.get("content")
                final_answer = content if isinstance(content, str) else (res.text if res is not None else "")
                break

            messages.append({
                "role": "assistant",
                "content": assistant_msg.get("content") or "",
                "tool_calls": tool_calls,
            })

            for call in tool_calls:
                call_id = str(call.get("id", "")) if isinstance(call, Mapping) else ""
                fn_obj = call.get("function", {}) if isinstance(call, Mapping) else {}
                tool_name = str(fn_obj.get("name", "")) if isinstance(fn_obj, Mapping) else ""
                raw_args = fn_obj.get("arguments", "{}") if isinstance(fn_obj, Mapping) else "{}"

                if isinstance(raw_args, Mapping):
                    parsed_args: dict[str, Any] = dict(raw_args)
                elif isinstance(raw_args, str):
                    try:
                        decoded_args = json.loads(raw_args) if raw_args.strip() else {}
                        parsed_args = dict(decoded_args) if isinstance(decoded_args, Mapping) else {}
                    except json.JSONDecodeError:
                        parsed_args = {}
                else:
                    parsed_args = {}

                result = self.toolset.execute(tool_name, parsed_args, context=context)
                err_msg = str(result.get("error") or "")
                gap_kind: str | None = None
                gap_name = tool_name
                if not result.get("ok"):
                    if err_msg.startswith("unknown_tool:"):
                        gap_kind = "unknown_tool"
                    elif err_msg.startswith("smartscript_not_found:"):
                        gap_kind = "smartscript_not_found"
                        gap_name = str(parsed_args.get("name") or tool_name)

                if gap_kind is not None:
                    new_specs = self._fire_capability_gap(
                        gap_kind,
                        gap_name,
                        {"goal": goal, "tool_name": tool_name, "arguments": parsed_args, "error": err_msg},
                    )
                    if new_specs:
                        self.toolset = self.toolset.with_tools(new_specs)
                        tool_schemas = self.toolset.to_openai_tools()
                        for spec in new_specs:
                            if spec.name not in capabilities_transmuted:
                                capabilities_transmuted.append(spec.name)
                        retry_name = gap_name if (gap_kind == "smartscript_not_found" and self.toolset.get(gap_name) is not None) else tool_name
                        retry_args = (parsed_args.get("inputs") or {}) if (retry_name != tool_name and isinstance(parsed_args.get("inputs"), Mapping)) else parsed_args
                        result = self.toolset.execute(retry_name, retry_args, context=context)

                tools_invoked.append(tool_name)
                self._record_explored(files_explored, explored_set, tool_name, parsed_args, result)

                if tool_name == "query_jev_s1":
                    cid = result.get("call_id")
                    if isinstance(cid, str) and cid:
                        jev_call_ids.append(cid)

                self._fire_after_tool(tool_name, parsed_args, result)
                messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": tool_name,
                    "content": json.dumps(result, ensure_ascii=False, default=str),
                })
        else:
            return AgenticEngineReceipt(
                status="error",
                answer="",
                served_model=served_model,
                jev_call_ids=jev_call_ids,
                doctrine_verdict=doctrine_verdict,
                capabilities_transmuted=capabilities_transmuted,
                turns=turns,
                tools_invoked=tools_invoked,
                files_explored=files_explored,
                cache_hits=cache_hits,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                error=f"max_turns_exceeded: {self.max_turns}",
            )

        status = "ok"
        error_out: str | None = None

        if self.jev_final_check:
            try:
                final_decision = ask_s1_pack(
                    {"goal": goal, "answer": redact_egress_text(final_answer)},
                    [
                        {
                            "id": "answer_addresses_goal",
                            "type": "noul",
                            "question": "Does the answer directly and accurately address the goal based on evidence?",
                        }
                    ],
                    model=HOSTED_JEV_MODEL_ID,
                    ask_pack_fn=self._jev_ask_fn,
                    caller_scope="fractalpus.smartscripts.agentic_engine.final_check",
                )
                if final_decision.call_id:
                    jev_call_ids.append(final_decision.call_id)
                if final_decision.status == "ok":
                    explicit_conf = _extract_explicit_confidence(final_decision)
                    if explicit_conf is not None and decide_tri_state(final_decision) == "hold":
                        status = "escalated"
                        error_out = "jev_final_check_hold"
                        self._fire_escalate(
                            "jev_final_check_hold",
                            {
                                "goal": goal,
                                "answer": final_answer,
                                "confidence": explicit_conf,
                                "call_id": final_decision.call_id,
                            },
                        )
            except Exception:
                pass

        structured_output = _parse_json_object(final_answer) if output_schema is not None else None

        return AgenticEngineReceipt(
            status=status,
            answer=final_answer,
            structured_output=structured_output,
            served_model=served_model,
            jev_call_ids=jev_call_ids,
            doctrine_verdict=doctrine_verdict,
            capabilities_transmuted=capabilities_transmuted,
            turns=turns,
            tools_invoked=tools_invoked,
            files_explored=files_explored,
            cache_hits=cache_hits,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            error=error_out,
        )
