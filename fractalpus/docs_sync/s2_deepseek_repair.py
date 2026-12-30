"""OpenRouter DeepSeek System-2 semantic prose repair & audit organ for living docs."""

from __future__ import annotations

import importlib
import inspect
import json
import os
import subprocess
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import OPENROUTER_DEEPSEEK_V41_1214_MODEL
from fractalpus.intel.openrouter_client import OpenRouterClient
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

ENGINE_NAME = "openrouter_s2"
DEFAULT_AGENT_ID = "living_docs_s2_repair"
DEFAULT_PROVIDER_SORT = "price"
DEFAULT_PROVIDER_ROUTING: dict[str, str] = {"sort": DEFAULT_PROVIDER_SORT}
DEFAULT_CACHE_REL_PATH = Path(".ops") / "cache" / "living_docs_s2_cache.sqlite"
DEFAULT_FORCE_AUDIT_CANDIDATES: tuple[str, ...] = ("README.md", "docs/ROADMAP.md")
DEFAULT_MAX_EXPLORATION_TURNS = 8
EXPLORATION_TOOLS: tuple[str, ...] = ("read_file", "search_code", "list_files", "git_log")

_SKIP_DIRS = frozenset({".git", "__pycache__", "node_modules", ".venv", "venv", ".mypy_cache", ".ruff_cache"})
_FORBIDDEN_FILENAMES = frozenset(
    {
        ".env",
        "secrets.json",
        "credentials.json",
        "id_rsa",
        "id_ed25519",
        "fractalpus.local.json",
    }
)
_FORBIDDEN_SUFFIXES = frozenset({".env", ".pem", ".key", ".p12", ".pfx", ".sqlite", ".db"})
_KEY_CONFIG_FILES: tuple[str, ...] = ("pyproject.toml", "docs/LIVING_DOCS_MANIFEST.json")

_SYSTEM_PROMPT = (
    "You are the Fractalpus System-2 Living Docs semantic truth auditor and surgical editor. "
    "You have rich cross-file neighborhood context (S0 facts, sibling living docs, recent git log, "
    "repo structure, and key config files) AND read-only exploration tools to verify claims against "
    "the actual repository before making edits. "
    "Never guess when you can verify: if a claim in the document references code, counts, CLI flags, "
    "or history that is not proven by the provided context, emit a tool call first.\n\n"
    "Available read-only tools (all strictly scoped inside repo_root):\n"
    '- read_file: {"path": "rel/path", "start_line": 1, "end_line": 200}\n'
    '- search_code: {"query": "substring", "path": ".", "max_matches": 50}\n'
    '- list_files: {"path": "."}\n'
    '- git_log: {"n": 15, "path": "optional/rel/path"}\n\n'
    "Return strictly valid JSON in ONE of these two shapes:\n"
    '1. Explore further: {"action": "tool", "tool": "read_file"|"search_code"|"list_files"|"git_log", "args": {...}}\n'
    '2. Final verdict: {"action": "final", "summary": "<concise summary>", '
    '"repairs": [{"original_excerpt": "...", "replacement_excerpt": "...", "reason": "..."}]}\n\n'
    "Every original_excerpt must be an exact, unique verbatim substring from the document. "
    "If the document has no genuine semantic drift, return an empty repairs list."
)


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _atomic_write_lf(path: Path, text: str) -> None:
    """Atomically write UTF-8 text with LF line endings."""
    normalized = _normalize_newlines(text)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(normalized)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _base_receipt(
    *,
    status: str,
    openrouter_model: str = OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    provider_sort: str = DEFAULT_PROVIDER_SORT,
    latency_ms: float = 0,
    cache_hit: bool = False,
    input_tokens: int = 0,
    output_tokens: int = 0,
    estimated_cost_usd: float = 0.0,
    repairs: list[dict[str, Any]] | None = None,
    applied_files: list[str] | None = None,
    summary: str = "",
    skipped_reason: str | None = None,
    error: str | None = None,
    exploration_steps: list[dict[str, Any]] | None = None,
    tool_calls_count: int = 0,
) -> dict[str, Any]:
    steps = list(exploration_steps) if exploration_steps is not None else []
    return {
        "engine": ENGINE_NAME,
        "status": status,
        "s2_status": status,
        "openrouter_model": openrouter_model,
        "provider_sort": provider_sort,
        "latency_ms": latency_ms,
        "cache_hit": bool(cache_hit),
        "input_tokens": int(input_tokens),
        "output_tokens": int(output_tokens),
        "estimated_cost_usd": round(float(estimated_cost_usd), 10),
        "repairs": list(repairs) if repairs is not None else [],
        "applied_files": list(applied_files) if applied_files is not None else [],
        "summary": summary,
        "skipped_reason": skipped_reason,
        "error": error,
        "exploration_steps": steps,
        "tool_calls_count": int(tool_calls_count),
    }


def _is_forbidden_rel_path(rel_path: Path) -> bool:
    """Return True for secret, credential, or internal VCS paths that tools must never read."""
    parts_lower = [part.lower() for part in rel_path.parts]
    if ".git" in parts_lower:
        return True
    if not parts_lower:
        return False
    name_lower = parts_lower[-1]
    if name_lower in _FORBIDDEN_FILENAMES or name_lower.startswith(".env."):
        return True
    if any(name_lower.endswith(suffix) for suffix in _FORBIDDEN_SUFFIXES):
        return True
    if "secrets" in parts_lower and name_lower.endswith(".json"):
        return True
    return ".ops" in parts_lower and ("secret" in name_lower or "key" in name_lower or "token" in name_lower)


def _resolve_target_path(repo_root: Path, rel_path: str) -> Path | None:
    """Resolve rel_path strictly inside repo_root; return None on traversal or forbidden paths."""
    if not rel_path or not isinstance(rel_path, str):
        return None
    root = repo_root.resolve()
    try:
        candidate = (root / rel_path).resolve()
        rel = candidate.relative_to(root)
    except (OSError, ValueError):
        return None
    if _is_forbidden_rel_path(rel):
        return None
    return candidate


def _run_git_log(repo_root: Path, *, n: int = 15, rel_path: str | None = None) -> dict[str, Any]:
    count = max(1, min(int(n), 100))
    cmd = ["git", "log", f"-n{count}", "--oneline"]
    if rel_path:
        target = _resolve_target_path(repo_root, rel_path)
        if target is None:
            return {"error": f"forbidden_or_invalid_path: {rel_path}"}
        cmd.extend(["--", str(target.relative_to(repo_root.resolve()))])
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"error": f"git_log_failed: {exc}"}
    if proc.returncode != 0:
        return {"error": (proc.stderr or "git_log_failed").strip()}
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    return {"commits": lines, "count": len(lines)}


def _list_top_level_dir(repo_root: Path, rel_dir: str) -> list[str]:
    target = _resolve_target_path(repo_root, rel_dir)
    if target is None or not target.is_dir():
        return []
    entries: list[str] = []
    try:
        for child in sorted(target.iterdir(), key=lambda p: p.name.lower()):
            if child.name in _SKIP_DIRS:
                continue
            suffix = "/" if child.is_dir() else ""
            entries.append(f"{child.name}{suffix}")
    except OSError:
        return []
    return entries


def _build_neighborhood_context(
    *,
    repo_root: Path | None,
    doc_texts: dict[str, str],
    active_rel_path: str,
) -> dict[str, Any]:
    """Gather rich cross-file neighborhood context for System-2 semantic verification."""
    siblings: list[dict[str, Any]] = []
    for sib_path, sib_text in doc_texts.items():
        if sib_path == active_rel_path:
            continue
        lines = sib_text.splitlines()
        siblings.append(
            {
                "path": sib_path,
                "lines": len(lines),
                "chars": len(sib_text),
                "preview": sib_text[:400],
            }
        )

    neighborhood: dict[str, Any] = {
        "sibling_docs": siblings,
    }
    if repo_root is None:
        return neighborhood

    git_res = _run_git_log(repo_root, n=15)
    neighborhood["recent_git_log"] = git_res.get("commits", [])

    neighborhood["repo_structure"] = {
        "fractalpus": _list_top_level_dir(repo_root, "fractalpus"),
        "scripts": _list_top_level_dir(repo_root, "scripts"),
    }

    configs: dict[str, str] = {}
    for cfg_rel in _KEY_CONFIG_FILES:
        cfg_path = _resolve_target_path(repo_root, cfg_rel)
        if cfg_path is not None and cfg_path.is_file():
            try:
                configs[cfg_rel] = cfg_path.read_text(encoding="utf-8", errors="replace")[:12000]
            except OSError:
                continue
    if configs:
        neighborhood["key_configs"] = configs

    return neighborhood


def _execute_exploration_tool(
    repo_root: Path | None,
    tool_name: str,
    args: dict[str, Any],
    *,
    doc_texts: dict[str, str],
) -> tuple[dict[str, Any], str]:
    """Execute one read-only exploration tool strictly scoped inside repo_root."""
    if tool_name == "read_file":
        rel_path = str(args.get("path") or "").strip()
        if not rel_path:
            return {"error": "missing_path"}, "error: missing_path"
        start_line = max(1, int(args.get("start_line") or 1))
        end_line = max(start_line, int(args.get("end_line") or (start_line + 199)))
        if repo_root is None:
            if rel_path in doc_texts:
                lines = doc_texts[rel_path].splitlines()
                snippet = lines[start_line - 1 : end_line]
                numbered = "\n".join(f"{start_line + idx}: {line}" for idx, line in enumerate(snippet))
                return (
                    {"path": rel_path, "start_line": start_line, "end_line": start_line + len(snippet) - 1, "content": numbered},
                    f"read {len(snippet)} lines from {rel_path} (in-memory)",
                )
            return {"error": "repo_root_unavailable"}, "error: repo_root_unavailable"
        target = _resolve_target_path(repo_root, rel_path)
        if target is None:
            return {"error": f"forbidden_or_invalid_path: {rel_path}"}, f"blocked: {rel_path}"
        if not target.is_file():
            return {"error": f"file_not_found: {rel_path}"}, f"not_found: {rel_path}"
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return {"error": f"read_failed: {exc}"}, f"error reading {rel_path}"
        lines = text.splitlines()
        snippet = lines[start_line - 1 : end_line]
        numbered = "\n".join(f"{start_line + idx}: {line}" for idx, line in enumerate(snippet))
        return (
            {
                "path": rel_path,
                "total_lines": len(lines),
                "start_line": start_line,
                "end_line": min(end_line, len(lines)),
                "content": numbered,
            },
            f"read {len(snippet)}/{len(lines)} lines from {rel_path}",
        )

    if tool_name == "list_files":
        rel_dir = str(args.get("path") or ".").strip() or "."
        if repo_root is None:
            return {"files": sorted(doc_texts.keys())}, f"listed {len(doc_texts)} in-memory docs"
        target = _resolve_target_path(repo_root, rel_dir)
        if target is None:
            return {"error": f"forbidden_or_invalid_path: {rel_dir}"}, f"blocked: {rel_dir}"
        if not target.is_dir():
            return {"error": f"dir_not_found: {rel_dir}"}, f"not_found: {rel_dir}"
        root_resolved = repo_root.resolve()
        entries: list[str] = []
        try:
            for child in sorted(target.iterdir(), key=lambda p: p.name.lower()):
                if child.name in _SKIP_DIRS:
                    continue
                rel_child = child.resolve().relative_to(root_resolved)
                if _is_forbidden_rel_path(rel_child):
                    continue
                entries.append(f"{rel_child.as_posix()}{'/' if child.is_dir() else ''}")
        except OSError as exc:
            return {"error": f"list_failed: {exc}"}, f"error listing {rel_dir}"
        return {"path": rel_dir, "entries": entries}, f"listed {len(entries)} entries in {rel_dir}"

    if tool_name == "search_code":
        query = str(args.get("query") or "")
        if not query:
            return {"error": "missing_query"}, "error: missing_query"
        rel_dir = str(args.get("path") or ".").strip() or "."
        max_matches = max(1, min(int(args.get("max_matches") or 50), 200))
        needle = query.lower()
        matches: list[dict[str, Any]] = []
        if repo_root is None:
            for doc_rel, doc_text in doc_texts.items():
                for line_no, line in enumerate(doc_text.splitlines(), start=1):
                    if needle in line.lower():
                        matches.append({"path": doc_rel, "line": line_no, "text": line[:240]})
                        if len(matches) >= max_matches:
                            return {"query": query, "matches": matches}, f"found {len(matches)} matches (in-memory)"
            return {"query": query, "matches": matches}, f"found {len(matches)} matches (in-memory)"
        target = _resolve_target_path(repo_root, rel_dir)
        if target is None:
            return {"error": f"forbidden_or_invalid_path: {rel_dir}"}, f"blocked: {rel_dir}"
        if not target.exists():
            return {"error": f"path_not_found: {rel_dir}"}, f"not_found: {rel_dir}"
        root_resolved = repo_root.resolve()
        search_files: list[Path] = []
        if target.is_file():
            search_files.append(target)
        else:
            for dirpath, dirnames, filenames in os.walk(target):
                dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
                for filename in sorted(filenames):
                    file_path = Path(dirpath) / filename
                    try:
                        rel_file = file_path.resolve().relative_to(root_resolved)
                    except (OSError, ValueError):
                        continue
                    if _is_forbidden_rel_path(rel_file):
                        continue
                    if file_path.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".ico", ".whl", ".zip", ".bin", ".exe", ".dll"}:
                        continue
                    search_files.append(file_path)
        for file_path in search_files:
            try:
                rel_posix = file_path.resolve().relative_to(root_resolved).as_posix()
                content = file_path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for line_no, line in enumerate(content.splitlines(), start=1):
                if needle in line.lower():
                    matches.append({"path": rel_posix, "line": line_no, "text": line[:240]})
                    if len(matches) >= max_matches:
                        return {"query": query, "matches": matches, "truncated": True}, f"found {len(matches)} matches (truncated)"
        return {"query": query, "matches": matches, "truncated": False}, f"found {len(matches)} matches for {query!r}"

    if tool_name == "git_log":
        if repo_root is None:
            return {"error": "repo_root_unavailable"}, "error: repo_root_unavailable"
        n = int(args.get("n") or 15)
        rel_path = args.get("path")
        res = _run_git_log(repo_root, n=n, rel_path=str(rel_path) if rel_path else None)
        if "error" in res:
            return res, f"error: {res['error']}"
        return res, f"returned {res.get('count', 0)} commits"

    return {"error": f"unknown_tool: {tool_name}"}, f"unknown_tool: {tool_name}"


def _select_audit_targets(
    doc_texts: dict[str, str],
    s1_findings: list[dict[str, Any]],
    *,
    force_audit: bool,
) -> dict[str, list[dict[str, Any]]]:
    """Group S1 findings by doc path, or select a sample doc when force_audit=True."""
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for finding in s1_findings:
        if not isinstance(finding, dict):
            continue
        doc_key = finding.get("file") or finding.get("doc") or finding.get("path")
        if isinstance(doc_key, str) and doc_key.strip():
            grouped[doc_key.strip()].append(finding)

    if grouped:
        return dict(grouped)

    if force_audit and doc_texts:
        for candidate in DEFAULT_FORCE_AUDIT_CANDIDATES:
            if candidate in doc_texts:
                return {candidate: []}
        first_key = next(iter(doc_texts))
        return {first_key: []}

    return {}


def _build_user_prompt(
    *,
    rel_path: str,
    facts: dict[str, Any],
    findings: list[dict[str, Any]],
    doc_text: str,
    neighborhood: dict[str, Any],
    exploration_history: list[dict[str, Any]],
) -> str:
    canonical_json = json.dumps(facts, indent=2, sort_keys=True, default=str)
    findings_json = json.dumps(findings, indent=2, sort_keys=True, default=str) if findings else "[]"
    neighborhood_json = json.dumps(neighborhood, indent=2, sort_keys=True, default=str)
    audit_mode = (
        "Flagged System-1 semantic contradiction(s):"
        if findings
        else "No System-1 findings were flagged; perform a proactive semantic truth audit."
    )
    parts = [
        f"Document path: {rel_path}",
        f"Canonical System-0 facts:\n```json\n{canonical_json}\n```",
        f"Cross-file neighborhood context:\n```json\n{neighborhood_json}\n```",
        f"{audit_mode}\n```json\n{findings_json}\n```",
        f"Document content:\n```markdown\n{doc_text}\n```",
    ]
    if exploration_history:
        history_json = json.dumps(exploration_history, indent=2, sort_keys=True, default=str)
        parts.append(f"Exploration tool results so far:\n```json\n{history_json}\n```")
    parts.append(
        "Respond with strict JSON: either "
        '{"action": "tool", "tool": "read_file"|"search_code"|"list_files"|"git_log", "args": {...}} '
        "OR "
        '{"action": "final", "summary": "...", "repairs": [{"original_excerpt": "...", '
        '"replacement_excerpt": "...", "reason": "..."}]}'
    )
    return "\n\n".join(parts)


def _extract_result_field(result: Any, key: str, default: Any = None) -> Any:
    if isinstance(result, dict):
        return result.get(key, default)
    return getattr(result, key, default)


def _parse_json_object(result: Any) -> dict[str, Any] | None:
    parsed = _extract_result_field(result, "parsed_json")
    if isinstance(parsed, dict):
        return parsed
    raw_text = _extract_result_field(result, "text", "")
    if isinstance(raw_text, str) and raw_text.strip():
        loaded = json.loads(raw_text)
        if isinstance(loaded, dict):
            return loaded
    return None


def _extract_repairs_from_payload(parsed: dict[str, Any]) -> tuple[str, list[dict[str, str]]]:
    summary = str(parsed.get("summary") or "").strip()
    raw_repairs = parsed.get("repairs")
    cleaned_repairs: list[dict[str, str]] = []
    if isinstance(raw_repairs, list):
        for item in raw_repairs:
            if not isinstance(item, dict):
                continue
            orig = item.get("original_excerpt")
            repl = item.get("replacement_excerpt")
            reason = item.get("reason")
            if not isinstance(orig, str) or not orig:
                continue
            if not isinstance(repl, str):
                continue
            cleaned_repairs.append(
                {
                    "original_excerpt": orig,
                    "replacement_excerpt": repl,
                    "reason": str(reason or "").strip(),
                }
            )
    return summary, cleaned_repairs


def _try_delegate_agentic_engine(
    *,
    repo_root: Path | None,
    facts: dict[str, Any],
    doc_texts: dict[str, str],
    findings: list[dict[str, Any]],
    max_exploration_turns: int,
    client: Any,
    write: bool = False,
) -> dict[str, Any] | None:
    """Delegate to shared SmartScriptAgenticEngine when available; otherwise return None."""
    try:
        mod = importlib.import_module("fractalpus.smartscripts.agentic_engine")
    except ImportError:
        return None
    engine_cls = getattr(mod, "SmartScriptAgenticEngine", None)
    if not callable(engine_cls):
        return None

    goal = (
        "Audit the living documentation files for genuine semantic drift against "
        "the canonical System-0 facts and flagged System-1 findings."
    )
    context: dict[str, Any] = {
        "facts": facts,
        "doc_texts": doc_texts,
        "findings": findings,
        "exploration_tools": list(EXPLORATION_TOOLS),
    }
    initial_files = sorted(doc_texts.keys())

    if isinstance(engine_cls, type) and callable(getattr(engine_cls, "run", None)):
        if write or client is None or not callable(getattr(client, "_execute_completion", None)):
            return None
        init_kwargs: dict[str, Any] = {}
        try:
            params = inspect.signature(engine_cls.__init__).parameters
        except (TypeError, ValueError):
            params = {}
        if "repo_root" in params and repo_root is not None:
            init_kwargs["repo_root"] = repo_root
        if "openrouter_client" in params:
            init_kwargs["openrouter_client"] = client
        if "max_turns" in params:
            init_kwargs["max_turns"] = max_exploration_turns
        if "system_prompt" in params:
            init_kwargs["system_prompt"] = _SYSTEM_PROMPT
        engine = engine_cls(**init_kwargs)
        delegated = engine.run(
            goal=goal,
            context=context,
            initial_files=initial_files,
        )
        if isinstance(delegated, dict):
            return delegated
        if hasattr(delegated, "status") and hasattr(delegated, "answer"):
            payload: dict[str, Any] | None = None
            structured = getattr(delegated, "structured_output", None)
            if isinstance(structured, dict):
                payload = structured
            else:
                answer = getattr(delegated, "answer", "")
                if isinstance(answer, str) and answer.strip():
                    try:
                        loaded = json.loads(answer)
                    except (json.JSONDecodeError, TypeError, ValueError):
                        loaded = None
                    if isinstance(loaded, dict):
                        payload = loaded
            summary = ""
            repairs: list[dict[str, str]] = []
            if payload is not None:
                summary, repairs = _extract_repairs_from_payload(payload)
            elif isinstance(getattr(delegated, "answer", None), str):
                summary = delegated.answer.strip()
            served_model = str(getattr(delegated, "served_model", "") or OPENROUTER_DEEPSEEK_V41_1214_MODEL)
            latency_ms = getattr(delegated, "latency_ms", 0) or 0
            cache_hits = bool(getattr(delegated, "cache_hits", 0))
            tools_invoked = getattr(delegated, "tools_invoked", None)
            tool_calls_count = len(tools_invoked) if isinstance(tools_invoked, (list, tuple)) else 0
            raw_status = str(getattr(delegated, "status", "ok") or "ok")
            if raw_status == "ok" and repairs:
                raw_status = "proposed"
            return _base_receipt(
                status=raw_status,
                openrouter_model=served_model,
                latency_ms=latency_ms,
                cache_hit=cache_hits,
                repairs=repairs,
                applied_files=[],
                summary=summary,
                error=getattr(delegated, "error", None),
                tool_calls_count=tool_calls_count,
            )
        return None

    runner = getattr(engine_cls, "run", engine_cls)
    if not callable(runner):
        return None
    delegated = runner(
        goal=goal,
        context=context,
        initial_files=initial_files,
    )
    return delegated if isinstance(delegated, dict) else None


def _call_ask_json(s2_client: Any, prompt: str, *, system: str) -> Any:
    ask_fn = s2_client.ask_json
    kwargs: dict[str, Any] = {"system": system}
    try:
        params = inspect.signature(ask_fn).parameters
    except (TypeError, ValueError):
        params = {}
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if has_var_kw or "model" in params:
        kwargs["model"] = OPENROUTER_DEEPSEEK_V41_1214_MODEL
    if has_var_kw or "provider" in params:
        kwargs["provider"] = dict(DEFAULT_PROVIDER_ROUTING)
    return ask_fn(prompt, **kwargs)


def _create_default_client(repo_root: Path | None) -> OpenRouterClient:
    if repo_root is not None:
        cache_path = Path(repo_root) / DEFAULT_CACHE_REL_PATH
        return OpenRouterClient(
            cache_path=cache_path,
            agent_id=DEFAULT_AGENT_ID,
            fail_open=True,
        )
    return OpenRouterClient(
        agent_id=DEFAULT_AGENT_ID,
        fail_open=True,
    )


def repair_semantic_doc_drift(
    facts: dict[str, Any],
    doc_texts: dict[str, str],
    s1_findings: list[dict[str, Any]],
    *,
    repo_root: Path | None = None,
    write: bool = False,
    offline: bool = False,
    client: Any | None = None,
    force_audit: bool = False,
    max_exploration_turns: int = DEFAULT_MAX_EXPLORATION_TURNS,
) -> dict[str, Any]:
    """Audit and optionally repair semantic doc drift using OpenRouter DeepSeek System-2."""
    if offline:
        return _base_receipt(
            status="offline",
            skipped_reason="offline_mode",
            openrouter_model=OPENROUTER_DEEPSEEK_V41_1214_MODEL,
            latency_ms=0,
            repairs=[],
            applied_files=[],
        )

    if not s1_findings and not force_audit:
        return _base_receipt(
            status="skipped_clean",
            skipped_reason="no_s1_semantic_drift",
            openrouter_model=OPENROUTER_DEEPSEEK_V41_1214_MODEL,
            latency_ms=0,
            repairs=[],
            applied_files=[],
        )

    s2_client = client if client is not None else _create_default_client(repo_root)
    if client is None and not s2_client.has_api_key():
        return _base_receipt(
            status="unconfigured",
            skipped_reason="OPENROUTER_API_KEY_missing",
            openrouter_model=OPENROUTER_DEEPSEEK_V41_1214_MODEL,
            latency_ms=0,
            repairs=[],
            applied_files=[],
        )

    targets = _select_audit_targets(doc_texts, s1_findings, force_audit=force_audit)
    if not targets:
        return _base_receipt(
            status="skipped_clean",
            skipped_reason="no_docs_to_audit",
            openrouter_model=OPENROUTER_DEEPSEEK_V41_1214_MODEL,
            latency_ms=0,
            repairs=[],
            applied_files=[],
        )

    active_targets = [(rel_path, findings) for rel_path, findings in targets.items() if rel_path in doc_texts]
    if not active_targets:
        return _base_receipt(
            status="skipped_clean",
            skipped_reason="flagged_docs_missing_from_doc_texts",
            openrouter_model=OPENROUTER_DEEPSEEK_V41_1214_MODEL,
            latency_ms=0,
            repairs=[],
            applied_files=[],
        )

    actual_model = OPENROUTER_DEEPSEEK_V41_1214_MODEL
    total_latency_ms = 0.0
    total_input_tokens = 0
    total_output_tokens = 0
    total_cost_usd = 0.0
    cache_hits: list[bool] = []
    all_repairs: list[dict[str, Any]] = []
    applied_files: list[str] = []
    summaries: list[str] = []
    errors: list[str] = []
    exploration_steps: list[dict[str, Any]] = []
    tool_calls_count = 0
    root_path = Path(repo_root) if repo_root is not None else None
    max_turns = max(1, int(max_exploration_turns))

    active_findings = [item for _, group in active_targets for item in group]
    delegated_receipt = _try_delegate_agentic_engine(
        repo_root=root_path,
        facts=facts,
        doc_texts=doc_texts,
        findings=active_findings,
        max_exploration_turns=max_turns,
        client=s2_client,
        write=write,
    )
    if delegated_receipt is not None:
        return delegated_receipt

    for rel_path, findings in active_targets:
        original_text = doc_texts[rel_path]
        neighborhood = _build_neighborhood_context(
            repo_root=root_path,
            doc_texts=doc_texts,
            active_rel_path=rel_path,
        )
        exploration_history: list[dict[str, Any]] = []
        final_payload: dict[str, Any] | None = None
        doc_failed = False

        for turn in range(1, max_turns + 1):
            prompt = _build_user_prompt(
                rel_path=rel_path,
                facts=facts,
                findings=findings,
                doc_text=original_text,
                neighborhood=neighborhood,
                exploration_history=exploration_history,
            )
            t0 = time.perf_counter()
            try:
                result = _call_ask_json(s2_client, prompt, system=_SYSTEM_PROMPT)
            except Exception as exc:  # noqa: BLE001
                total_latency_ms += (time.perf_counter() - t0) * 1000.0
                errors.append(f"{rel_path}: {exc}")
                doc_failed = True
                break

            call_latency = _extract_result_field(result, "latency_ms", None)
            if isinstance(call_latency, (int, float)):
                total_latency_ms += float(call_latency)
            else:
                total_latency_ms += (time.perf_counter() - t0) * 1000.0

            res_model = _extract_result_field(result, "model", None)
            if isinstance(res_model, str) and res_model.strip():
                actual_model = res_model.strip()

            total_input_tokens += int(_extract_result_field(result, "input_tokens", 0) or 0)
            total_output_tokens += int(_extract_result_field(result, "output_tokens", 0) or 0)
            total_cost_usd += float(_extract_result_field(result, "estimated_cost_usd", 0.0) or 0.0)
            cache_hits.append(bool(_extract_result_field(result, "cache_hit", False)))

            ok = bool(_extract_result_field(result, "ok", False))
            if not ok:
                res_error = _extract_result_field(result, "error", "openrouter_call_failed")
                errors.append(f"{rel_path}: {res_error}")
                doc_failed = True
                break

            try:
                parsed = _parse_json_object(result)
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                errors.append(f"{rel_path}: invalid_json_response: {exc}")
                doc_failed = True
                break

            if parsed is None:
                final_payload = {"summary": "", "repairs": []}
                break

            action = str(parsed.get("action") or "").strip().lower()
            if action == "tool":
                tool_name = str(parsed.get("tool") or "").strip()
                raw_args = parsed.get("args")
                tool_args = raw_args if isinstance(raw_args, dict) else {}
                tool_result, result_summary = _execute_exploration_tool(
                    root_path,
                    tool_name,
                    tool_args,
                    doc_texts=doc_texts,
                )
                tool_calls_count += 1
                exploration_steps.append(
                    {
                        "turn": turn,
                        "tool": tool_name,
                        "args": tool_args,
                        "result_summary": result_summary,
                    }
                )
                exploration_history.append(
                    {
                        "turn": turn,
                        "tool": tool_name,
                        "args": tool_args,
                        "result": tool_result,
                    }
                )
                continue

            # Accept explicit {"action": "final", ...} OR direct {"summary": ..., "repairs": ...}.
            final_payload = parsed
            break

        if doc_failed:
            continue

        if final_payload is None:
            errors.append(f"{rel_path}: max_exploration_turns_exceeded ({max_turns})")
            continue

        doc_summary, doc_repairs = _extract_repairs_from_payload(final_payload)
        if doc_summary:
            summaries.append(f"{rel_path}: {doc_summary}")

        updated_text = original_text
        file_modified = False
        target_path = _resolve_target_path(root_path, rel_path) if (write and root_path is not None) else None
        for repair in doc_repairs:
            orig_excerpt = repair["original_excerpt"]
            repl_excerpt = repair["replacement_excerpt"]
            match_count = updated_text.count(orig_excerpt)
            applied = False
            if target_path is not None and match_count == 1 and orig_excerpt != repl_excerpt:
                updated_text = updated_text.replace(orig_excerpt, repl_excerpt, 1)
                file_modified = True
                applied = True
            all_repairs.append(
                {
                    "file": rel_path,
                    "original_excerpt": orig_excerpt,
                    "replacement_excerpt": repl_excerpt,
                    "reason": repair["reason"],
                    "unique_match": match_count == 1,
                    "applied": applied,
                }
            )

        if file_modified and target_path is not None:
            _atomic_write_lf(target_path, updated_text)
            if rel_path not in applied_files:
                applied_files.append(rel_path)

    all_failed = len(errors) == len(active_targets)
    if all_failed:
        status = "error"
    elif applied_files:
        status = "repaired"
    elif all_repairs:
        status = "proposed"
    else:
        status = "ok"

    return _base_receipt(
        status=status,
        openrouter_model=actual_model,
        latency_ms=round(total_latency_ms, 3),
        cache_hit=bool(cache_hits) and all(cache_hits),
        input_tokens=total_input_tokens,
        output_tokens=total_output_tokens,
        estimated_cost_usd=total_cost_usd,
        repairs=all_repairs,
        applied_files=applied_files,
        summary=" | ".join(summaries),
        skipped_reason=None,
        error="; ".join(errors) if errors else None,
        exploration_steps=exploration_steps,
        tool_calls_count=tool_calls_count,
    )
