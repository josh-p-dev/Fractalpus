"""Gear 2 (S2): Path-jailed read-only exploration tools, context collector, and OpenRouter shim."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .constants import (
    _FORBIDDEN_PATH_TOKENS,
    _S2_TOOL_MANIFEST,
    _SKIP_DIRS,
    SMARTSCRIPT_RELPATH,
    _resolve_openrouter_floor_model,
)


def _is_forbidden_readonly_path(rel_posix: str) -> bool:
    low = rel_posix.lower().replace("\\", "/")
    parts = [p for p in low.split("/") if p]
    if any(p == "env" or p.startswith(".env") for p in parts):
        return True
    if any(part in _SKIP_DIRS for part in parts):
        return True
    return any(tok in low for tok in _FORBIDDEN_PATH_TOKENS)


def _safe_resolve_under_root(repo_root: Path, raw_path: str) -> Path | None:
    if not raw_path or "\x00" in raw_path:
        return None
    root = repo_root.resolve()
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve()
        rel = resolved.relative_to(root).as_posix()
    except (OSError, ValueError):
        return None
    if _is_forbidden_readonly_path(rel):
        return None
    return resolved


def _safe_git_log(repo_root: Path, *, rel_path: str | None = None, limit: int = 8) -> str:
    n = max(1, int(limit or 8))
    cmd = ["git", "log", f"-n{n}", "--oneline"]
    if rel_path:
        cmd.extend(["--", rel_path])
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"error: git log failed: {exc}"
    if proc.returncode != 0:
        return f"error: git log exited {proc.returncode}: {proc.stderr.strip()}"
    return proc.stdout.strip() or "(no git history)"


def _run_readonly_s2_tool(
    repo_root: Path,
    tool_name: str,
    args: Mapping[str, Any] | None = None,
) -> str:
    """Execute a strictly path-jailed read-only exploration tool for System-2."""
    root = Path(repo_root).resolve()
    params = dict(args or {})
    name = str(tool_name or "").strip().lower()

    if name == "read_file":
        raw_path = str(params.get("path") or "").strip()
        resolved = _safe_resolve_under_root(root, raw_path)
        if resolved is None:
            return f"error: forbidden or invalid path {raw_path!r}"
        if not resolved.is_file():
            return f"error: file not found {raw_path!r}"
        try:
            lines = resolved.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            return f"error: could not read {raw_path!r}: {exc}"
        start = params.get("start_line")
        end = params.get("end_line")
        if start is not None or end is not None:
            s_idx = max(0, int(start or 1) - 1)
            e_idx = int(end) if end is not None else len(lines)
            lines = lines[s_idx:e_idx]
        return "\n".join(lines)

    if name == "list_files":
        raw_prefix = str(params.get("path_prefix") or ".").strip() or "."
        resolved = _safe_resolve_under_root(root, raw_prefix)
        if resolved is None:
            return f"error: forbidden or invalid path {raw_prefix!r}"
        if not resolved.is_dir():
            return f"error: directory not found {raw_prefix!r}"
        entries: list[str] = []
        for dirpath, dirnames, filenames in os.walk(resolved):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
            for fname in sorted(filenames):
                full = Path(dirpath) / fname
                try:
                    rel = full.relative_to(root).as_posix()
                except ValueError:
                    continue
                if _is_forbidden_readonly_path(rel):
                    continue
                entries.append(rel)
                if len(entries) >= 200:
                    return "\n".join(entries) + "\n... (truncated at 200 entries)"
        return "\n".join(entries) or "(empty)"

    if name == "search_code":
        query = str(params.get("query") or "").strip()
        if not query:
            return "error: empty search query"
        prefix = str(params.get("path_prefix") or "").strip()
        roots = [root / prefix] if prefix else [root / "fractalpus", root / "scripts", root / "tests"]
        matches: list[str] = []
        for base in roots:
            if not base.exists():
                continue
            resolved_base = _safe_resolve_under_root(root, str(base))
            if resolved_base is None:
                continue
            walk_paths = (
                [resolved_base]
                if resolved_base.is_file()
                else [
                    Path(dp) / fn
                    for dp, dns, fns in os.walk(resolved_base)
                    if not dns.__setitem__(slice(None), sorted(d for d in dns if d not in _SKIP_DIRS))
                    for fn in sorted(fns)
                    if fn.endswith((".py", ".json", ".toml", ".md"))
                ]
            )
            for fpath in walk_paths:
                try:
                    rel = fpath.relative_to(root).as_posix()
                except ValueError:
                    continue
                if _is_forbidden_readonly_path(rel):
                    continue
                try:
                    for lineno, line in enumerate(
                        fpath.read_text(encoding="utf-8", errors="replace").splitlines(),
                        start=1,
                    ):
                        if query in line:
                            matches.append(f"{rel}:{lineno}: {line.strip()[:200]}")
                            if len(matches) >= 60:
                                return "\n".join(matches)
                except OSError:
                    continue
        return "\n".join(matches) or "(no matches)"

    if name == "git_log":
        raw_path = str(params.get("path") or "").strip()
        rel_path: str | None = None
        if raw_path:
            resolved = _safe_resolve_under_root(root, raw_path)
            if resolved is None:
                return f"error: forbidden or invalid path {raw_path!r}"
            rel_path = resolved.relative_to(root).as_posix()
        limit = int(params.get("limit") or 8)
        return _safe_git_log(root, rel_path=rel_path, limit=limit)

    return f"error: unknown tool {tool_name!r}"


def _collect_architectural_context(
    repo_root: Path,
    s0_facts: Mapping[str, Any],
    s1_verdict: Mapping[str, Any],
) -> dict[str, Any]:
    """Gather rich cross-file architectural neighborhood context for S2."""
    root = Path(repo_root).resolve()
    context_files: list[str] = []
    anchor_sources: list[dict[str, Any]] = []
    seen_files: set[str] = set()

    for rel in list(s0_facts.get("file_globs") or [])[:6]:
        resolved = _safe_resolve_under_root(root, str(rel))
        if resolved is None or not resolved.is_file():
            continue
        norm_rel = resolved.relative_to(root).as_posix()
        if norm_rel in seen_files:
            continue
        seen_files.add(norm_rel)
        try:
            src = resolved.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        anchor_sources.append(
            {
                "path": norm_rel,
                "source": src,
                "total_chars": len(src),
            }
        )
        context_files.append(norm_rel)

    # Key config & SmartScript metadata
    configs: list[dict[str, Any]] = []
    for cfg_rel in ("pyproject.toml", SMARTSCRIPT_RELPATH.as_posix()):
        resolved = _safe_resolve_under_root(root, cfg_rel)
        if resolved is None or not resolved.is_file():
            continue
        norm_rel = resolved.relative_to(root).as_posix()
        try:
            text = resolved.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        configs.append({"path": norm_rel, "content": text})
        if norm_rel not in context_files:
            context_files.append(norm_rel)

    # Recent repository git history
    git_history = _safe_git_log(root, limit=8)

    # Callers referencing the failing anchor file stems
    callers: list[dict[str, Any]] = []
    for item in anchor_sources[:3]:
        stem = Path(item["path"]).stem
        if not stem or stem.startswith("test_"):
            continue
        hits = _run_readonly_s2_tool(root, "search_code", {"query": stem})
        if hits and not hits.startswith(("error:", "(no matches)")):
            callers.append({"symbol": stem, "hits": hits.splitlines()[:15]})

    payload: dict[str, Any] = {
        "s0_facts": dict(s0_facts),
        "s1_verdict": dict(s1_verdict),
        "anchor_sources": anchor_sources,
        "callers": callers,
        "configs": configs,
        "git_history": git_history,
        "available_tools": list(_S2_TOOL_MANIFEST),
    }
    payload["context_chars"] = len(json.dumps(payload, ensure_ascii=False, default=str))
    payload["context_files"] = context_files
    return payload


def _try_run_smartscript_agentic_engine(
    task: Mapping[str, Any],
    repo_root: Path,
    context: Mapping[str, Any],
    *,
    system_prompt: str,
    model: str,
    max_exploration_turns: int,
) -> Mapping[str, Any] | None:
    """Delegate to canonical ``SmartScriptAgenticEngine`` when importable on ``main``."""
    try:
        from fractalpus.smartscripts.agentic_engine import SmartScriptAgenticEngine
    except ImportError:
        return None

    engine = SmartScriptAgenticEngine(
        repo_root=repo_root,
        default_model=model,
        agent_id="ci_failure_triage",
        max_exploration_turns=max_exploration_turns,
    )
    raw = engine.run(
        task=dict(task),
        context=dict(context),
        system_prompt=system_prompt,
    )
    if not isinstance(raw, Mapping):
        return None

    parsed = raw.get("result") if isinstance(raw.get("result"), Mapping) else raw
    return {
        "root_cause_summary": str(parsed.get("root_cause_summary") or parsed.get("explanation") or ""),
        "fix_prescription": str(parsed.get("fix_prescription") or parsed.get("recommended_permanent_fix") or ""),
        "target_files": list(parsed.get("target_files") or []),
        "verification_command": str(parsed.get("verification_command") or ""),
        "confidence": float(parsed.get("confidence", 0.85) or 0.85),
        "openrouter_model": str(raw.get("model") or model),
        "s2_cache_hit": bool(raw.get("cache_hit", False)),
        "s2_context_chars": int(raw.get("context_chars", context.get("context_chars") or 0) or 0),
        "s2_context_files": list(raw.get("context_files") or context.get("context_files") or []),
        "s2_tool_calls": list(raw.get("tool_calls") or []),
        "s2_exploration_turns": int(raw.get("exploration_turns", 1) or 1),
    }


def _default_s2_openrouter_client(
    s0_facts: Mapping[str, Any],
    s1_verdict: Mapping[str, Any],
    *,
    repo_root: Path | None = None,
    max_exploration_turns: int | None = None,
) -> Mapping[str, Any]:
    """Live OpenRouter ``:floor`` S2 synthesis with full context and read-only tool loop."""
    from fractalpus.intel.openrouter_client import OpenRouterClient

    model_slug = _resolve_openrouter_floor_model()
    resolved_root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    arch_ctx = _collect_architectural_context(resolved_root, s0_facts, s1_verdict)
    s2_context_chars = int(arch_ctx.get("context_chars") or 0)
    s2_context_files = list(arch_ctx.get("context_files") or [])

    if max_exploration_turns is None:
        env_turns = os.environ.get("FRACTALPUS_S2_MAX_EXPLORATION_TURNS", "").strip()
        try:
            turn_budget = int(env_turns) if env_turns else 5
        except ValueError:
            turn_budget = 5
    else:
        turn_budget = int(max_exploration_turns)
    turn_budget = max(1, turn_budget)

    system_prompt = (
        "You are Fractalpus's 3-Gear CI Failure Triage Synthesizer. "
        "You receive S0 deterministic facts (nodeids, anchors, error lines, SHA-256 fingerprint), "
        "the calibrated S1 Jev failure-family classification, FULL cross-file architectural context "
        "(anchor source files, callers, configs, git history), and read-only exploration tools "
        "(read_file, search_code, list_files, git_log). "
        "Respond with strict JSON in ONE of two shapes:\n"
        '1) Explore more: {"action": "explore", "tool_requests": [{"tool": "<name>", "args": {...}}]}\n'
        '2) Final prescription: {"action": "final", "root_cause_summary": str, '
        '"fix_prescription": str, "target_files": [str], "verification_command": str, "confidence": 0..1}'
    )

    canonical = _try_run_smartscript_agentic_engine(
        {"s0_facts": dict(s0_facts), "s1_verdict": dict(s1_verdict)},
        resolved_root,
        arch_ctx,
        system_prompt=system_prompt,
        model=model_slug,
        max_exploration_turns=turn_budget,
    )
    if canonical is not None:
        return canonical

    client = OpenRouterClient(
        default_model=model_slug,
        cache_enabled=True,
        auto_provider_routing=True,
        fail_open=False,
        agent_id="ci_failure_triage",
    )
    if not client.has_api_key():
        raise RuntimeError("openrouter_api_key_missing")

    history: list[dict[str, Any]] = [
        {"role": "initial_architectural_context", "content": arch_ctx},
    ]
    executed_tool_calls: list[dict[str, Any]] = []
    exploration_turns = 0
    any_cache_hit = False
    final_parsed: Mapping[str, Any] | None = None
    answered_model = model_slug

    for turn_idx in range(turn_budget):
        exploration_turns = turn_idx + 1
        is_final_turn = turn_idx + 1 >= turn_budget
        prompt_payload: dict[str, Any] = {
            "turn": exploration_turns,
            "max_exploration_turns": turn_budget,
            "history": history,
        }
        if is_final_turn:
            prompt_payload["final_turn_instruction"] = (
                "This is your FINAL turn. Do NOT request more tools. "
                'Respond ONLY with {"action": "final", "root_cause_summary": str, '
                '"fix_prescription": str, "target_files": [str], '
                '"verification_command": str, "confidence": 0..1}.'
            )
        resp = client.ask_json(
            json.dumps(prompt_payload, ensure_ascii=False, default=str),
            system=system_prompt,
            model=model_slug,
        )
        if not getattr(resp, "ok", False):
            raise RuntimeError(f"openrouter_s2_failed:{getattr(resp, 'error', 'unknown')}")
        if bool(getattr(resp, "cache_hit", False)):
            any_cache_hit = True
        answered_model = str(getattr(resp, "model", None) or model_slug)
        parsed = getattr(resp, "parsed_json", None)
        if not isinstance(parsed, Mapping):
            raise TypeError("openrouter_s2_invalid_response")

        action = str(parsed.get("action") or "final").strip().lower()
        tool_requests = parsed.get("tool_requests")
        if action == "explore" and isinstance(tool_requests, list) and tool_requests and not is_final_turn:
            turn_results: list[dict[str, Any]] = []
            for req in tool_requests:
                if not isinstance(req, Mapping):
                    continue
                t_name = str(req.get("tool") or "").strip()
                t_args = req.get("args") if isinstance(req.get("args"), Mapping) else {}
                output = _run_readonly_s2_tool(resolved_root, t_name, t_args)
                record = {"tool": t_name, "args": dict(t_args), "output_chars": len(output)}
                executed_tool_calls.append(record)
                turn_results.append({"tool": t_name, "args": dict(t_args), "output": output})
            history.append({"role": "tool_results", "turn": exploration_turns, "results": turn_results})
            continue

        if action == "explore" and is_final_turn:
            finalize_payload = {
                "final_only": True,
                "instruction": (
                    "Exploration budget ended. Synthesize your final answer NOW strictly as JSON: "
                    '{"action": "final", "root_cause_summary": str, "fix_prescription": str, '
                    '"target_files": [str], "verification_command": str, "confidence": 0..1}'
                ),
                "history": history,
            }
            fin_resp = client.ask_json(
                json.dumps(finalize_payload, ensure_ascii=False, default=str),
                system=system_prompt,
                model=model_slug,
            )
            if getattr(fin_resp, "ok", False) and isinstance(getattr(fin_resp, "parsed_json", None), Mapping):
                parsed = fin_resp.parsed_json
                if bool(getattr(fin_resp, "cache_hit", False)):
                    any_cache_hit = True
                answered_model = str(getattr(fin_resp, "model", None) or answered_model)

        final_parsed = parsed
        break

    if final_parsed is None:
        raise RuntimeError("openrouter_s2_no_final_response")

    return {
        "root_cause_summary": str(final_parsed.get("root_cause_summary") or final_parsed.get("explanation") or ""),
        "fix_prescription": str(final_parsed.get("fix_prescription") or final_parsed.get("recommended_permanent_fix") or ""),
        "target_files": [str(f) for f in (final_parsed.get("target_files") or []) if str(f).strip()],
        "verification_command": str(final_parsed.get("verification_command") or ""),
        "confidence": float(final_parsed.get("confidence", 0.85) or 0.85),
        "openrouter_model": answered_model,
        "s2_cache_hit": any_cache_hit,
        "s2_context_chars": s2_context_chars,
        "s2_context_files": s2_context_files,
        "s2_tool_calls": executed_tool_calls,
        "s2_exploration_turns": exploration_turns,
    }
