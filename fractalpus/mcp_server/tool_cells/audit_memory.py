"""Lazy MCP tool-group handlers for architect scan, exorcise audit, and memory query."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from fractalpus.mcp_server.tool_cells.error_hints import MCPToolError, json_safe
from fractalpus.mcp_server.tool_cells.security import (
    _is_forbidden_secret_path,
    validate_safe_repo_path,
)


def tool_fractalpus_architect_scan(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    from fractalpus.architect import scan_contention

    top_n = int(args.get("top_n", 10))
    max_commits = int(args.get("max_commits", 100))
    exclude_tests = bool(args.get("exclude_tests", True))
    return scan_contention(
        repo_path=repo_root,
        top_n=top_n,
        max_commits=max_commits,
        exclude_tests=exclude_tests,
    )


def tool_fractalpus_exorcise(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    from fractalpus.exorcist import harvest_repo_evidence

    target_root = validate_safe_repo_path(args.get("subpath"), repo_root, allow_none=True)
    max_files = int(args.get("max_files", 200))
    packet = harvest_repo_evidence(target_root, max_files=max_files)
    return {
        "mode": "read_only_diagnosis",
        "mutated": False,
        "target_root": str(target_root),
        "evidence": json_safe(packet),
    }


def tool_fractalpus_memory_query(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    ops_rel = args.get("ops_dir", ".ops")
    ops_path = validate_safe_repo_path(ops_rel, repo_root, allow_none=False)
    query = str(args.get("query") or "").strip()
    raw_max = args.get("max_results", 10)
    if isinstance(raw_max, bool) or not isinstance(raw_max, int) or raw_max < 1:
        raise MCPToolError("'max_results' must be a positive integer.")
    include_scars = bool(args.get("include_scars", True))

    empty_consult: dict[str, Any] = {
        "prompt_block": "",
        "cache_hit": False,
        "chars": 0,
        "sections": {"scars": "", "smartscripts": "", "prior_art": ""},
    }
    if not ops_path.exists() or not ops_path.is_dir():
        return {
            "query": query,
            "ops_dir": str(ops_path),
            "ops_present": False,
            "consult": empty_consult,
            "matches": [],
            "count": 0,
        }

    consult_result = dict(empty_consult)
    try:
        from fractalpus.rsi.consult import consult_context

        consult_result = consult_context(
            repo_root=repo_root,
            ops_dir=ops_path,
            brief_text=query,
            use_cache=False,
            include_scars=include_scars,
        )
    except Exception:  # noqa: BLE001, S110 - optional RSI consult context
        pass

    tokens = [tok.lower() for tok in re.findall(r"[A-Za-z0-9_.\-]{2,}", query)]
    matches: list[dict[str, Any]] = []
    allowed_suffixes = {".md", ".json", ".jsonl"}
    candidates: list[Path] = []
    try:
        for child in sorted(ops_path.rglob("*")):
            if not child.is_file():
                continue
            if child.suffix.lower() not in allowed_suffixes:
                continue
            if _is_forbidden_secret_path(child):
                continue
            try:
                resolved = validate_safe_repo_path(child, repo_root, allow_none=False)
            except MCPToolError:
                continue
            candidates.append(resolved)
    except OSError:
        candidates = []

    for fpath in candidates:
        if len(matches) >= raw_max:
            break
        try:
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = str(fpath.relative_to(repo_root))
        lower_text = text.lower()
        lower_rel = rel.lower()
        if tokens and not any(tok in lower_text or tok in lower_rel for tok in tokens):
            continue
        snippet = ""
        if tokens:
            for line in text.splitlines():
                if any(tok in line.lower() for tok in tokens):
                    snippet = line.strip()[:240]
                    break
        if not snippet:
            snippet = text.strip().replace("\n", " ")[:240]
        matches.append({"path": rel, "snippet": snippet})

    return {
        "query": query,
        "ops_dir": str(ops_path),
        "ops_present": True,
        "consult": json_safe(consult_result),
        "matches": matches,
        "count": len(matches),
    }
