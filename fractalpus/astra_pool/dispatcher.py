"""Run disjoint Codex jobs. Relative working directories and reports use repo_root.

Ownership names are relative to each checkout and compared across checkouts,
including files that do not exist yet. A 429 defers pending work without
replaying a potentially mutating mission.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
from glob import escape
from pathlib import Path
from types import ModuleType
from typing import Any, Sequence

from fractalpus._paths import load_plugin_script
from fractalpus.frontier.wave_planner import globs_intersect, normalize_repo_glob
from fractalpus.smartscripts import recorder
from fractalpus.smartscripts.dag import resolve_adaptive_concurrency


@dataclass(frozen=True)
class AstraMissionSpec:
    slot: str
    mode: str
    cwd: str | Path
    prompt: str
    model: str = "gpt-6.3-astra"
    effort: str = "auto"
    owned_globs: Sequence[str] = ()
    output_path: str | Path | None = None
    timeout_s: int = 480


def _normalize(pattern: str) -> str:
    if not isinstance(pattern, str) or pattern.strip().startswith(("/", "\\")):
        raise ValueError(f"Expected a relative ownership glob, got {pattern!r}")
    normalized = normalize_repo_glob(pattern)
    return "/".join(part for part in normalized.split("/") if part != ".").casefold()


def _overlap(a: str, b: str) -> bool:
    # fnmatch also matches across separators. The wave planner handles
    # intersecting wildcard pairs and ** matching zero directories.
    return (
        a.startswith(b + "/") or b.startswith(a + "/")
        or fnmatchcase(a, b) or fnmatchcase(b, a) or globs_intersect(a, b)
    )


def _claim(claims: list[tuple[str, str]], slot: str, pattern: str) -> None:
    for owner, other in claims:
        if owner != slot and _overlap(pattern, other):
            raise ValueError(f"Ownership overlap: {owner} ({other}) and {slot} ({pattern})")
    claims.append((slot, pattern))


def validate_disjoint_missions(missions: Sequence[AstraMissionSpec]) -> None:
    """Reject ambiguous ownership and duplicate slots before any process starts."""
    slots: set[str] = set()
    claims: list[tuple[str, str]] = []
    for m in missions:
        if not isinstance(m.slot, str) or not re.fullmatch(r"[\w-][\w.-]*", m.slot):
            raise ValueError(f"Invalid slot name {m.slot!r}")
        if m.slot.casefold() in slots:
            raise ValueError(f"Duplicate slot {m.slot!r}")
        slots.add(m.slot.casefold())
        if not isinstance(m.owned_globs, (tuple, list)):
            raise ValueError(f"{m.slot}: owned_globs must be a list of relative patterns")
        if m.mode == "challenger" and not m.owned_globs:
            raise ValueError(f"{m.slot}: a writable mission requires owned_globs")
        for raw in m.owned_globs:
            _claim(claims, m.slot, _normalize(raw))


def _physical(cwd: Path, pattern: str = "") -> str:
    """Resolve the literal prefix, including symlinks, before comparing workspaces."""
    parts = pattern.replace("\\", "/").split("/") if pattern else []
    prefix = cwd
    while parts and not re.search(r"[*?\[]", parts[0]):
        prefix /= parts.pop(0)
    # The planner accepts relative patterns only, so keep drive letters below a common root.
    return "/".join(["fs", escape(prefix.resolve().as_posix()), *parts]).casefold()


def _plan(
    missions: Sequence[AstraMissionSpec], root: Path, portable: ModuleType,
) -> list[AstraMissionSpec]:
    validate_disjoint_missions(missions)
    outputs = {(root / ".ops/capability_ledger.jsonl").resolve()}
    claims = [("<ledger>", _physical(root / ".ops/capability_ledger.jsonl"))]
    planned = []
    for m in missions:
        if m.mode not in portable.VALID_MODES or m.effort not in portable.VALID_EFFORTS:
            raise ValueError(f"{m.slot}: invalid mode or effort")
        if m.model not in portable.APPROVED_MODELS:
            raise ValueError(f"{m.slot}: unapproved model {m.model!r}")
        if type(m.timeout_s) is not int or m.timeout_s <= 0:
            raise ValueError(f"{m.slot}: timeout_s must be a positive integer")
        if not isinstance(m.prompt, str) or not m.prompt.strip():
            raise ValueError(f"{m.slot}: empty prompt")
        cwd = (root / m.cwd).resolve()
        if not cwd.is_dir():
            raise ValueError(f"{m.slot}: missing working directory {cwd}")
        output = (root / (m.output_path or f".ops/astra_pool/{m.slot}.md")).resolve()
        if output.is_dir() or any(output.is_relative_to(p) or p.is_relative_to(output) for p in outputs):
            raise ValueError(f"{m.slot}: conflicting output path {output}")
        outputs.add(output)
        _claim(claims, m.slot, _physical(output))
        for pattern in m.owned_globs:
            _claim(claims, m.slot, _physical(cwd, pattern.strip()))
        prompt = m.prompt
        if m.owned_globs:
            scope = ", ".join(m.owned_globs)
            prompt = f"Owned paths: {scope}. Never edit outside this scope.\n\n{prompt}"
        prompt = portable.prepare_dispatch_prompt(
            caller_prompt=prompt, cwd=cwd, all_paths=[cwd, output],
        )
        planned.append(replace(m, cwd=cwd, output_path=output, prompt=prompt))

    return planned


def _emit(
    ledger: Path, state: str, execution_id: str, detail: dict[str, Any], parent: str | None = None,
) -> str:
    failures = recorder.get_deferred_write_failures()
    event = recorder.emit_capability_ledger_event(
        ledger, capability_id="astra-pool", kind="cli", state=state,
        execution_id=execution_id, parent_event_id=parent, detail=detail,
    )
    if recorder.get_deferred_write_failures() != failures:
        raise OSError(f"Failed to persist Astra receipt to {ledger}")
    return event["event_id"]


def _run_one(
    m: AstraMissionSpec, portable: ModuleType, exe: Path, ledger: Path,
) -> dict[str, Any]:
    effort = m.effort
    if effort == "auto":
        if portable.jev_gates is None:
            effort = portable.DEFAULT_EFFORT
        else:
            files, diff = portable._collect_git_diff(m.cwd)
            effort = portable.jev_gates.resolve_proportional_sniper_effort(
                files=files, diff_text=diff, cwd=m.cwd, live=False,
            )["effort"]

    output = Path(m.output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    execution_id = uuid.uuid4().hex
    result = dict(slot=m.slot, mode=m.mode, model=m.model, effort=effort,
                  cwd=str(m.cwd), output_path=str(output), execution_id=execution_id)
    # A stale report can never satisfy this invocation, even on a zero exit.
    with tempfile.TemporaryDirectory(dir=output.parent) as staging:
        report = Path(staging) / "report.md"
        argv = portable.build_codex_argv(
            codex_exe=exe, mode=m.mode, cwd=m.cwd, model=m.model, effort=effort,
            output_path=report, images=[], strict_config=False, ephemeral=False,
            skip_git_repo_check=not (m.cwd / ".git").exists(),
            review_base=None, review_commit=None, review_uncommitted=False,
            review_title=None, has_prompt=True,
        )
        with subprocess.Popen(
            argv, cwd=m.cwd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, start_new_session=os.name != "nt",
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        ) as proc:
            try:
                parent = _emit(ledger, "invoked", execution_id, result)
                _, stderr = proc.communicate(m.prompt.encode("utf-8"), timeout=m.timeout_s)
                result["exit_code"] = proc.returncode
                if proc.returncode:
                    limited = bool(re.search(rb"\b429\b|too many requests|rate limit", stderr, re.I))
                    result["error"] = "rate_limited" if limited else "codex_failed"
            except subprocess.TimeoutExpired:
                result.update(exit_code=124, error="timeout")
            finally:
                if proc.poll() is None:
                    portable._kill_process_tree(proc)
                    if proc.poll() is None:
                        proc.kill()

        if result["exit_code"] == 0:
            try:
                data = report.read_bytes() if report.is_file() else b""
                if data.strip():
                    report.replace(output)
                    result.update(output_bytes=len(data), output_sha256=hashlib.sha256(data).hexdigest())
                else:
                    result.update(error="empty_output")
            except OSError as exc:
                result.update(error=str(exc))
    result["ok"] = "error" not in result
    _emit(ledger, "effective" if result["ok"] else "terminal_run", execution_id, result, parent)
    return result


def run_astra_pool(
    missions: Sequence[AstraMissionSpec], *, repo_root: str | Path,
    dry_run: bool = False, max_concurrency: int | None = None,
) -> dict[str, Any]:
    """Validate the whole batch, then collect per-slot results in manifest order."""
    if not missions:
        raise ValueError("Expected at least one mission")
    if max_concurrency is not None and (type(max_concurrency) is not int or max_concurrency <= 0):
        raise ValueError("max_concurrency must be a positive integer")
    root = Path(repo_root).resolve()
    portable = load_plugin_script("invoke_astra_portable")
    jobs = _plan(missions, root, portable)
    if dry_run:
        return {"ok": True, "dry_run": True, "missions": [
            dict(slot=m.slot, mode=m.mode, cwd=str(m.cwd), output_path=str(m.output_path),
                 model=m.model, effort=m.effort, owned_globs=list(m.owned_globs), timeout_s=m.timeout_s)
            for m in jobs
        ]}

    exe = portable.discover_codex_exe().resolve()
    ledger = root / ".ops/capability_ledger.jsonl"
    results = {}
    pending = iter(jobs)
    active = {}
    limited = False
    # ThreadPoolExecutor creates threads lazily. Only submit work for the
    # current headroom so a 429 can stop admission before queued jobs launch.
    with ThreadPoolExecutor(max_workers=max_concurrency or len(jobs)) as pool:
        while True:
            capacity = resolve_adaptive_concurrency()["effective_concurrency"]
            while not limited and len(active) < min(capacity, max_concurrency or len(jobs)):
                job = next(pending, None)
                if job is None:
                    break
                active[pool.submit(_run_one, job, portable, exe, ledger)] = job.slot
            if not active:
                break
            done, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in done:
                slot = active.pop(future)
                try:
                    result = future.result()
                except (ValueError, OSError, subprocess.SubprocessError) as exc:
                    result = dict(slot=slot, ok=False, error=str(exc))
                results[slot] = result
                limited |= result.get("error") == "rate_limited"
    for job in pending:
        results[job.slot] = dict(slot=job.slot, ok=False, error="deferred_after_429")
    return {"ok": all(r["ok"] for r in results.values()), "dry_run": False,
            "missions": [results[m.slot] for m in jobs]}
