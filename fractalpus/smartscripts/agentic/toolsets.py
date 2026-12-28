"""Composable tool specifications and default curiosity/actuation toolsets."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import fnmatch
import inspect
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.intel.openrouter_client import redact_egress_text
from fractalpus.smartscripts.agentic.safety import (
    _normalize_allowed_patterns,
    _path_matches_allowed,
    _walk_safe_files,
    resolve_safe_path,
)
from fractalpus.smartscripts.jev_s1_adapter import (
    ALLOWED_WIRE_TYPES,
    ask_s1_pack,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "ToolSpec",
    "Toolset",
    "default_curiosity_toolset",
    "scoped_actuation_toolset",
]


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
        slice_text = "" if e < s else "\n".join(lines[s - 1 : e])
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
            **windows_silent_subprocess_kwargs(),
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
            **windows_silent_subprocess_kwargs(),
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
