"""Run disjoint Codex jobs. Relative working directories and reports use repo_root.

Ownership names are relative to each checkout and compared across checkouts,
including files that do not exist yet. A 429 defers pending work without
replaying a potentially mutating mission.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from glob import escape
from pathlib import Path
from types import ModuleType
from typing import Any, Mapping, Sequence

from fractalpus._paths import load_plugin_script
from fractalpus.board_cells.glob_overlap import (
    globs_may_overlap as globs_intersect,
    normalize_owned_glob as normalize_repo_glob,
)
from fractalpus.smartscripts import recorder
from fractalpus.smartscripts.dag import resolve_adaptive_concurrency

_WIN32_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
WINDOWS_PROMPT_STDIN_FILE_THRESHOLD_BYTES = 8192
_VERDICT_MODES = {"challenger", "audit", "review"}
_RECEIPT_LOCK = threading.Lock()


def _default_model() -> str:
    return load_plugin_script("invoke_astra_portable").DEFAULT_MODEL


@dataclass(frozen=True)
class AstraMissionSpec:
    slot: str
    mode: str
    cwd: str | Path
    prompt: str
    model: str = field(default_factory=_default_model)
    effort: str = "auto"
    owned_globs: Sequence[str] = ()
    output_path: str | Path | None = None
    timeout_s: int = 480
    source_pr: str = "#0"
    compile_scars: bool = True
    depends_on: list[str] = field(default_factory=list)


def resolve_active_wave_id(repo_root: Path | None = None, explicit: str = "") -> str:
    for candidate in (explicit, os.environ.get("FRACTALPUS_WAVE_ID", "")):
        if candidate.strip():
            return candidate.strip()
    try:
        path = (repo_root or Path.cwd()) / ".ops/MISSION.json"
        wave = json.loads(path.read_text(encoding="utf-8-sig"))["active_wave"]["wave"]
        if isinstance(wave, str) and wave.strip():
            return wave.strip()
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return "rev57"


_OPENING_PASS = re.compile(r"^(?:#+\s*)?verdict\s*:\s*pass\.?$", re.I)
_VERDICT_HEADER = re.compile(r"^[ \t#*_-]*verdict\s*[:\-–—]", re.I | re.M)
_VERDICT = re.compile(
    r"^(?:verdict\s*[:\-–—]\s*)?(pass|fail|block\s+merge|unknown|error)\b"
    r"(?=\s*(?:$|[.:,!\-–—(]))", re.I,
)
_SUMMARY = re.compile(r"\b(P[012])\s*[:=]\s*(\d+)\b|\b(\d+)\s+(P[012])\b", re.I)
_SEVERITY = re.compile(r"^\[?(P[012])\b\]?\s*[:\-–—]?\s*(.*)", re.I)
_PATH = re.compile(r"(?<![\w./])(?:[\w.*?-]+/)*[\w.*?-]+\.[a-zA-Z]\w*(?=[:#\s,;|)\]]|$)")


def _finding(severity: str, lines: list[str]) -> dict[str, Any]:
    text = "\n".join(lines).strip()
    title, *examples = re.split(r"\bcounterexample\s*[:\-]", text, maxsplit=1, flags=re.I)
    return {
        "severity": severity,
        "title": title.splitlines()[0].strip(" -|") if title else severity,
        "counterexample": examples[0].strip() if examples else text,
        "affected_paths": list(dict.fromkeys(_PATH.findall(text.replace("\\", "/")))),
    }


def parse_astra_audit_report(report_text: str, *, exit_code: int = 0) -> dict[str, Any]:
    """Count each structured finding once, using explicit totals as lower bounds."""
    totals = dict.fromkeys(("P0", "P1", "P2"), 0)
    findings = []
    # A test result in the body must never authorize a PR or dependent job.
    opening = report_text.lstrip().partition("\n")[0].strip()
    opening_pass = _OPENING_PASS.fullmatch(opening.replace("**", "").replace("__", ""))
    verdicts = set()
    severity = ""
    body: list[str] = []
    fence = ""

    def finish() -> None:
        if severity and body:
            findings.append(_finding(severity, body))
        body.clear()

    for raw in report_text.splitlines():
        line = raw.strip()
        if line.startswith(("~~~", "```")):
            if not fence or line.startswith(fence):
                fence = "" if fence else line[:3]
            continue
        if fence or not line:
            continue
        heading = line.startswith("#")
        line = re.sub(r"^(?:#+\s*|[-*+]\s+|\d+[.)]\s+)", "", line)
        line = re.sub(r"(?<![/\\])\*\*(?![/\\])", "", line)
        line = line.replace("__", "").replace("`", "").strip()
        verdict = _VERDICT.match(line)
        if verdict:
            verdicts.add(verdict[1].upper())
        counts = list(_SUMMARY.finditer(line))
        for match in counts:
            key = (match[1] or match[4]).upper()
            totals[key] = max(totals[key], int(match[2] or match[3]))
        if counts or verdict or heading or line.startswith("|"):
            finish()
            severity = ""
        if counts or verdict:
            continue
        if line.startswith("|"):
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            if len(cells) >= 3 and cells[0].upper() in totals:
                findings.append(_finding(cells[0].upper(), [cells[2], cells[1], *cells[3:]]))
            continue
        marker = _SEVERITY.match(line)
        if marker:
            finish()
            severity, line = marker[1].upper(), marker[2].strip()
            if re.fullmatch(r"(?:none|no findings|n/a)\.?", line, re.I):
                severity = ""
        if severity and line:
            body.append(line)
    finish()

    for key in totals:
        totals[key] = max(totals[key], sum(f["severity"] == key for f in findings))
    if exit_code or totals["P0"] or totals["P1"] or verdicts - {"PASS", "UNKNOWN", "ERROR"}:
        verdict = "FAIL"
    elif opening_pass and verdicts == {"PASS"}:
        verdict = "PASS"
    else:
        verdict = "UNKNOWN"
    parsed = dict(verdict=verdict, findings=findings, p0_count=totals["P0"],
                  p1_count=totals["P1"], p2_count=totals["P2"])
    # A successful process exit does not establish that the reviewer saw the diff.
    report = report_text.replace('`', "").replace("**", "")
    if re.search(r"(?im)^diff_verified\s*[:=]\s*true\s*$", report):
        parsed["diff_verified"] = True
    failed = re.search(
        r"(?im)^\s*(?:(?:[-*]|\d+[.)])\s*)?(?:\[[^\]\n]+\]\s*)*(?:"
        r"diff_verified\s*[:=]\s*false\b|"
        r"(?:(?:I|we) )?(?:cannot|can't|could not|couldn't|unable to|failed to) (?:read|access|inspect|run|obtain) "
        r"(?:the )?(?:git )?diff\b|unreadable (?:git )?diff\b|"
        r"(?:git diff(?:[ \t]+\S+)*?|diff)\s+(?:is |was )?"
        r"(?:unreadable|unavailable|failed|cannot be read|could not be read)\b)",
        report,
    )
    if "ERROR" in verdicts or failed:
        parsed["diff_verified"] = False
        parsed["error"] = "audit_incomplete"
    return parsed


def build_review_disposition(
    *,
    pr_id: str = "#0",
    reviewed_sha: str = "",
    base_sha: str = "",
    merge_base_sha: str = "",
    base_ref: str = "",
    parsed: Mapping[str, Any] | None = None,
    exit_code: int = 0,
    error: str = "",
    timed_out: bool | None = None,
    scar_compilation: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a fail-closed T14 ReviewDisposition linking Astra catches to compiled immunity."""
    data = dict(parsed or {})
    findings = list(data.get("findings") or [])
    p0_count = int(data.get("p0_count") or 0)
    p1_count = int(data.get("p1_count") or 0)
    p2_count = int(data.get("p2_count") or 0)
    err_str = str(error or data.get("error") or "")
    resolved_exit_code = int(exit_code)
    is_timed_out = (
        bool(timed_out)
        if timed_out is not None
        else (resolved_exit_code == 124 or err_str.strip().lower() in ("timeout", "timed_out"))
    )
    raw_verdict = str(data.get("verdict") or "UNKNOWN").upper()
    has_blocking_findings = p0_count > 0 or p1_count > 0 or any(
        str(f.get("severity") or "").upper() in ("P0", "P1") for f in findings if isinstance(f, Mapping)
    )
    if err_str or resolved_exit_code != 0 or is_timed_out:
        verdict = "FAIL" if has_blocking_findings else "UNKNOWN"
    elif has_blocking_findings:
        verdict = "FAIL"
    elif raw_verdict == "PASS":
        verdict = "PASS"
    else:
        verdict = "FAIL" if raw_verdict == "FAIL" else "UNKNOWN"
    claims: list[str] = []
    for item in findings:
        for rel in item.get("affected_paths") or ():
            norm = str(rel).replace("\\", "/").removeprefix("./")
            if norm and norm not in claims:
                claims.append(norm)
    sc = dict(scar_compilation or {})
    rule_ids = [str(r["rule_id"]) for r in (sc.get("promoted_rules") or ()) if isinstance(r, Mapping) and r.get("rule_id")]
    tablet_ids = [str(t) for t in (sc.get("compiled_tablet_ids") or ()) if t]
    if not tablet_ids:
        tablet_ids = [str(t["tablet_id"]) for t in (sc.get("compiled_tablets") or ()) if isinstance(t, Mapping) and t.get("tablet_id")]
    disposition = "approve" if verdict == "PASS" else ("repair_required" if verdict == "FAIL" else "unverified_hold")
    return {
        "schema_version": "1.0",
        "pr_id": str(pr_id or "#0"),
        "reviewed_sha": str(reviewed_sha or "").lower(),
        "base_sha": str(base_sha or "").lower(),
        "merge_base_sha": str(merge_base_sha or base_sha or "").lower(),
        "base_ref": str(base_ref or ""),
        "verdict": verdict,
        "findings": findings,
        "p0_count": p0_count,
        "p1_count": p1_count,
        "p2_count": p2_count,
        "affected_claims": sorted(claims),
        "hold_merge": verdict != "PASS",
        "disposition": disposition,
        "compiled_rule_ids": sorted(dict.fromkeys(rule_ids)),
        "compiled_tablet_ids": sorted(dict.fromkeys(tablet_ids)),
        "exit_code": resolved_exit_code,
        "timed_out": is_timed_out,
        "error": err_str,
        "timestamp_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


@contextmanager
def _receipt_lock(path: Path):
    # Lock a stable sibling because replacing the receipt changes its inode.
    with _RECEIPT_LOCK, path.with_suffix(".lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
        yield  # Closing the file releases the lock on either platform.


def _recorded_p0(path: Path, head_sha: str) -> bool:
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, RecursionError):
        return False
    if not isinstance(previous, dict) or previous.get("head_sha") != head_sha:
        return False
    return any(
        isinstance(scope, dict) and type(scope.get("p0_count")) is int and scope["p0_count"] > 0
        for scope in (previous, previous.get("review_disposition"))
    )


def write_astra_pre_pr_receipt(
    repo_root: Path, *, head_sha: str, base_sha: str, base_ref: str,
    parsed: Mapping[str, Any], report_path: Path | None = None, output_sha256: str = "",
    model: str = "", effort: str = "", wave_id: str = "", merge_base_sha: str = "",
    review_disposition: Mapping[str, Any] | None = None,
    scar_compilation: Mapping[str, Any] | None = None,
    exit_code: int | None = None,
    timed_out: bool | None = None,
    error: str | None = None,
) -> Path:
    head_sha = head_sha.lower()
    if not re.fullmatch(r"[0-9a-f]{40}", head_sha):
        raise ValueError("Expected a full HEAD SHA")
    resolved_base_sha = base_sha.lower()
    resolved_merge_base_sha = (
        merge_base_sha.lower()
        if merge_base_sha
        else (_git_sha(repo_root, "merge-base", base_ref, "HEAD") if base_ref else "")
        or resolved_base_sha
    )
    rd = dict(review_disposition) if review_disposition is not None else None
    resolved_exit_code = (
        int(exit_code)
        if exit_code is not None
        else (int(rd["exit_code"]) if rd and rd.get("exit_code") is not None else None)
    )
    resolved_error = str(error or parsed.get("error") or (rd or {}).get("error") or "")
    resolved_timed_out: bool | None = (
        bool(timed_out)
        if timed_out is not None
        else (bool(rd["timed_out"]) if rd and rd.get("timed_out") is not None else None)
    )
    if resolved_timed_out is None and (
        resolved_exit_code == 124
        or resolved_error.strip().lower() in ("timeout", "timed_out")
    ):
        resolved_timed_out = True
    path = repo_root / ".ops/pre_pr_receipts" / f"{head_sha}.astra.json"
    receipt = dict(
        schema_version="1.0", verdict=parsed["verdict"], head_sha=head_sha,
        base_sha=resolved_base_sha, merge_base_sha=resolved_merge_base_sha,
        base_ref=base_ref, p0_count=parsed.get("p0_count", 0),
        p1_count=parsed.get("p1_count", 0), p2_count=parsed.get("p2_count", 0),
        findings=parsed.get("findings", []), model=model, effort=effort,
        report_path=str(report_path or ""), output_sha256=output_sha256,
        wave_id=resolve_active_wave_id(repo_root, wave_id),
        timestamp_utc=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    )
    for scope in (parsed, rd or {}):
        if "diff_verified" in scope:
            receipt["diff_verified"] = scope["diff_verified"] is True
            if not receipt["diff_verified"]:
                resolved_error = resolved_error or "audit_incomplete"
                break
    if resolved_exit_code is not None:
        receipt["exit_code"] = resolved_exit_code
    if resolved_timed_out is not None:
        receipt["timed_out"] = resolved_timed_out
    if resolved_error:
        receipt["error"] = resolved_error
    if rd is not None:
        receipt["review_disposition"] = rd
    if scar_compilation is not None:
        receipt["scar_compilation"] = dict(scar_compilation)
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temp = Path(stream.name)
    try:
        with stream:
            json.dump(receipt, stream, indent=2)
        with _receipt_lock(path):
            # Keep the original evidence intact on an incomplete retry. A
            # previous PASS must still be replaced by the failed attempt.
            incomplete = (
                resolved_timed_out or resolved_exit_code or resolved_error
                or (rd or {}).get("disposition") == "unverified_hold"
                or parsed["verdict"] in ("ERROR", "UNKNOWN")
            )
            if not (incomplete and _recorded_p0(path, head_sha)):
                os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    return path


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


def _validate_dependencies(missions: Sequence[AstraMissionSpec]) -> dict[str, list[str]]:
    """Reject unknown, malformed, or circular lane dependencies before dispatch."""
    slot_map = {m.slot.casefold(): m.slot for m in missions}
    deps_by_slot: dict[str, list[str]] = {}
    in_degree: dict[str, int] = {}
    dependents: dict[str, list[str]] = {m.slot: [] for m in missions}
    for m in missions:
        raw_deps = m.depends_on
        if not isinstance(raw_deps, (tuple, list)):
            raise ValueError(f"{m.slot}: depends_on must be a list of slot names")
        resolved: list[str] = []
        seen: set[str] = set()
        for dep in raw_deps:
            if not isinstance(dep, str) or not dep.strip():
                raise ValueError(f"{m.slot}: invalid dependency name {dep!r}")
            key = dep.strip().casefold()
            if key not in slot_map:
                raise ValueError(f"{m.slot}: unknown dependency {dep!r}")
            canonical = slot_map[key]
            if canonical == m.slot:
                raise ValueError(f"{m.slot}: circular dependency on itself")
            if canonical not in seen:
                seen.add(canonical)
                resolved.append(canonical)
                dependents[canonical].append(m.slot)
        deps_by_slot[m.slot] = resolved
        in_degree[m.slot] = len(resolved)
    queue = [m.slot for m in missions if in_degree[m.slot] == 0]
    visited = 0
    while queue:
        current = queue.pop(0)
        visited += 1
        for child in dependents[current]:
            in_degree[child] -= 1
            if in_degree[child] == 0:
                queue.append(child)
    if visited != len(missions):
        cyclic = sorted(slot for slot, deg in in_degree.items() if deg > 0)
        raise ValueError(f"Circular dependency detected among slots: {', '.join(cyclic)}")
    return deps_by_slot


def validate_disjoint_missions(missions: Sequence[AstraMissionSpec]) -> None:
    """Reject ambiguous ownership, duplicate slots, and invalid dependencies before start."""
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
    _validate_dependencies(missions)


def _physical(cwd: Path, pattern: str = "") -> str:
    """Resolve the literal prefix, including symlinks, before comparing workspaces."""
    parts = pattern.replace("\\", "/").split("/") if pattern else []
    prefix = cwd
    while parts and not re.search(r"[*?\[]", parts[0]):
        prefix /= parts.pop(0)
    # The planner accepts relative patterns only, so keep drive letters below a common root.
    return "/".join(["fs", escape(prefix.resolve().as_posix()), *parts]).casefold()


def validate_output_path(m: AstraMissionSpec, root: Path) -> Path:
    """Check the destination's Git index, even for missing files or another checkout."""
    output = (root / (m.output_path or f".ops/astra_pool/{m.slot}.md")).resolve()
    for checkout in output.parents:
        if not (checkout / ".git").exists():
            continue
        relative = output.relative_to(checkout).as_posix()
        literal = ":(literal,icase)" if os.name == "nt" else ":(literal)"
        try:
            proc = subprocess.run(
                ["git", "ls-files", "-z", "--", literal + relative], cwd=checkout,
                capture_output=True, timeout=15, check=True, creationflags=_WIN32_NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError(f"{m.slot}: cannot verify output_path against Git index: {output}") from exc
        if proc.stdout:
            raise ValueError(f"{m.slot}: output_path targets a Git-tracked file: {output}")
    return output


def _plan(
    missions: Sequence[AstraMissionSpec], root: Path, portable: ModuleType,
) -> list[AstraMissionSpec]:
    validate_disjoint_missions(missions)
    prerequisites = {dep.strip().casefold() for m in missions for dep in m.depends_on}
    outputs = {(root / ".ops/capability_ledger.jsonl").resolve()}
    claims = [("<ledger>", _physical(root / ".ops/capability_ledger.jsonl"))]
    planned = []
    for m in missions:
        if not m.model or m.model == "default":
            m = replace(m, model=portable.DEFAULT_MODEL)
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
        output = validate_output_path(m, root)
        if output.is_dir() or any(output.is_relative_to(p) or p.is_relative_to(output) for p in outputs):
            raise ValueError(f"{m.slot}: conflicting output path {output}")
        outputs.add(output)
        _claim(claims, m.slot, _physical(output))
        for pattern in m.owned_globs:
            _claim(claims, m.slot, _physical(cwd, pattern.strip()))
        prompt = m.prompt
        if m.mode in _VERDICT_MODES and m.slot.casefold() in prerequisites:
            prompt += "\n\nStart the report with Verdict: PASS or Verdict: FAIL on its own line."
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


def _git_sha(cwd: Path, *args: str) -> str:
    try:
        proc = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=15,
            creationflags=_WIN32_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    sha = proc.stdout.strip().lower()
    return sha if not proc.returncode and re.fullmatch(r"[0-9a-f]{40}", sha) else ""


def _audit_refs(cwd: Path, base: str) -> tuple[str, str]:
    if not re.fullmatch(r"\w[\w./-]*", base) or ".." in base:
        raise ValueError("Invalid base ref")
    head = _git_sha(cwd, "rev-parse", "HEAD")
    base_sha = _git_sha(cwd, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}") if head else ""
    return head, base_sha


def _compile_scars(m: AstraMissionSpec, text: str, wave_id: str) -> dict[str, Any]:
    try:
        from fractalpus.rsi.scar_compiler import compile_scars_from_astra_report
    except ImportError as exc:
        return {"ok": False, "skipped": "compiler_unavailable", "error": str(exc)}
    try:
        return compile_scars_from_astra_report(
            text, repo_root=Path(m.cwd), source_pr=m.source_pr, wave_id=wave_id,
        )
    except Exception as exc:
        # A failed optional compilation must not discard a completed audit.
        return {"ok": False, "error": str(exc)}


def _record_audit(
    m: AstraMissionSpec, result: dict[str, Any], text: str, base: str, refs: tuple[str, str],
) -> None:
    parsed = parse_astra_audit_report(text, exit_code=result["exit_code"])
    result.update(parsed, findings_count=len(parsed["findings"]))
    if result["exit_code"] == 0 and parsed["verdict"] == "UNKNOWN":
        result["terminal_reason"] = "unparsed_verdict"
    root = Path(m.cwd)
    head_sha, base_sha = refs
    scar_compilation: dict[str, Any] | None = None
    merge_base_sha = base_sha
    if head_sha and _audit_refs(root, base) != refs:
        result["error"] = "audit_refs_changed"
        result["review_disposition"] = build_review_disposition(
            pr_id=m.source_pr, reviewed_sha=head_sha, base_sha=base_sha,
            merge_base_sha=base_sha, base_ref=base, parsed=parsed,
            exit_code=result["exit_code"], error="audit_refs_changed",
        )
        return
    if head_sha:
        merge_base_sha = _git_sha(root, "merge-base", base, "HEAD") or base_sha
    # Persist the non-PASS receipt BEFORE optional scar compilation so an interrupted
    # compile can never leave a previous PASS receipt usable for this SHA.
    err_str = str(result.get("error") or "")
    is_timed_out = bool(
        result.get("timed_out") is True
        or result["exit_code"] == 124
        or err_str.strip().lower() in ("timeout", "timed_out")
    )
    provisional_disposition = build_review_disposition(
        pr_id=m.source_pr, reviewed_sha=head_sha, base_sha=base_sha,
        merge_base_sha=merge_base_sha, base_ref=base, parsed=parsed,
        exit_code=result["exit_code"], error=err_str, timed_out=is_timed_out,
    )
    result["review_disposition"] = provisional_disposition
    result["compiled_tablet_ids"] = []
    if head_sha:
        path = write_astra_pre_pr_receipt(
            root, head_sha=head_sha, base_sha=base_sha, merge_base_sha=merge_base_sha,
            base_ref=base, parsed=parsed,
            report_path=Path(m.output_path) if result.get("output_bytes") else None,
            output_sha256=result.get("output_sha256", ""), model=m.model,
            effort=result["effort"], wave_id=result["wave_id"],
            review_disposition=provisional_disposition,
            exit_code=result["exit_code"], timed_out=is_timed_out, error=err_str,
        )
        result["astra_receipt_path"] = str(path)
        result["astra_receipt"] = json.loads(path.read_text(encoding="utf-8"))
    if m.compile_scars and (
        parsed["verdict"] == "FAIL" or parsed.get("p0_count", 0) > 0 or parsed.get("p1_count", 0) > 0
    ):
        scar_compilation = _compile_scars(m, text, result["wave_id"])
        result["scar_compilation"] = scar_compilation
        disposition = build_review_disposition(
            pr_id=m.source_pr, reviewed_sha=head_sha, base_sha=base_sha,
            merge_base_sha=merge_base_sha, base_ref=base, parsed=parsed,
            exit_code=result["exit_code"], error=err_str, timed_out=is_timed_out,
            scar_compilation=scar_compilation,
        )
        result["review_disposition"] = disposition
        result["compiled_tablet_ids"] = list(disposition["compiled_tablet_ids"])
        if head_sha:
            path = write_astra_pre_pr_receipt(
                root, head_sha=head_sha, base_sha=base_sha, merge_base_sha=merge_base_sha,
                base_ref=base, parsed=parsed,
                report_path=Path(m.output_path) if result.get("output_bytes") else None,
                output_sha256=result.get("output_sha256", ""), model=m.model,
                effort=result["effort"], wave_id=result["wave_id"],
                review_disposition=disposition, scar_compilation=scar_compilation,
                exit_code=result["exit_code"], timed_out=is_timed_out, error=err_str,
            )
            result["astra_receipt_path"] = str(path)
            result["astra_receipt"] = json.loads(path.read_text(encoding="utf-8"))


def _prepare_codex_prompt_transport(
    argv: Sequence[str],
    prompt: str,
    *,
    staging_dir: Path,
    is_windows: bool | None = None,
) -> tuple[list[str], bytes, Path | None]:
    """Keep codex argv compact and stage large prompts to a UTF-8 stdin file."""
    prompt_bytes = prompt.encode("utf-8")
    safe_argv = [str(arg) for arg in argv if str(arg) != prompt]
    if "-" not in safe_argv:
        safe_argv.append("-")
    use_windows = (os.name == "nt") if is_windows is None else bool(is_windows)
    if (use_windows or len(prompt_bytes) > WINDOWS_PROMPT_STDIN_FILE_THRESHOLD_BYTES) and (
        len(prompt_bytes) > WINDOWS_PROMPT_STDIN_FILE_THRESHOLD_BYTES
    ):
        prompt_file_path = Path(staging_dir) / "prompt_stdin.txt"
        prompt_file_path.write_bytes(prompt_bytes)
        return safe_argv, prompt_bytes, prompt_file_path
    return safe_argv, prompt_bytes, None


def _run_one(
    m: AstraMissionSpec, portable: ModuleType, exe: Path, ledger: Path, wave_id: str,
    *, issue_pr_receipt: bool = False, live_jev: bool | str = "auto",
) -> dict[str, Any]:
    effort = m.effort
    if effort == "auto":
        if portable.jev_gates is None:
            effort = portable.DEFAULT_EFFORT
        else:
            files, diff = portable._collect_git_diff(m.cwd)
            resolved_live_jev = "auto" if live_jev is None else live_jev
            effort = portable.jev_gates.resolve_proportional_sniper_effort(
                files=files, diff_text=diff, cwd=m.cwd, live=resolved_live_jev,
            )["effort"]

    output = Path(m.output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    execution_id = uuid.uuid4().hex
    result = dict(slot=m.slot, mode=m.mode, model=m.model, effort=effort, wave_id=wave_id,
                  cwd=str(m.cwd), output_path=str(output), execution_id=execution_id)
    audit = bool(issue_pr_receipt)
    if audit:
        match = re.search(r"\bgit\s+diff\s+(\S+?)\.\.\.HEAD\b", m.prompt)
        base = match[1] if match else "origin/main"
        refs = _audit_refs(m.cwd, base)
    data = b""
    # A stale report can never satisfy this invocation, even on a zero exit.
    with tempfile.TemporaryDirectory(dir=output.parent) as staging:
        staging_dir = Path(staging)
        report = staging_dir / "report.md"
        argv = portable.build_codex_argv(
            codex_exe=exe, mode=m.mode, cwd=m.cwd, model=m.model, effort=effort,
            output_path=report, images=[], strict_config=False, ephemeral=False,
            skip_git_repo_check=not (m.cwd / ".git").exists(),
            review_base=None, review_commit=None, review_uncommitted=False,
            review_title=None, has_prompt=True,
        )
        safe_argv, prompt_bytes, prompt_file_path = _prepare_codex_prompt_transport(
            argv, m.prompt, staging_dir=staging_dir,
        )
        prompt_fh = None
        try:
            if prompt_file_path is not None:
                prompt_fh = prompt_file_path.open("rb")
                result["prompt_transport"] = "stdin_file"
                stdin_arg: Any = prompt_fh
            else:
                result["prompt_transport"] = "stdin_pipe"
                stdin_arg = subprocess.PIPE
            with subprocess.Popen(
                safe_argv, cwd=m.cwd, stdin=stdin_arg, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, start_new_session=os.name != "nt",
                creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP | _WIN32_NO_WINDOW
                               if os.name == "nt" else 0),
            ) as proc:
                try:
                    parent = _emit(ledger, "invoked", execution_id, result.copy())
                    if prompt_fh is not None:
                        _, stderr = proc.communicate(timeout=m.timeout_s)
                    else:
                        _, stderr = proc.communicate(prompt_bytes, timeout=m.timeout_s)
                    result["exit_code"] = proc.returncode
                    if proc.returncode:
                        limited = bool(re.search(rb"\b429\b|too many requests|rate limit", stderr, re.I))
                        result["error"] = "rate_limited" if limited else "codex_failed"
                except subprocess.TimeoutExpired:
                    result.update(exit_code=124, error="timeout", timed_out=True)
                finally:
                    if proc.poll() is None:
                        portable._kill_process_tree(proc)
                        if proc.poll() is None:
                            proc.kill()
        finally:
            if prompt_fh is not None:
                prompt_fh.close()
            if prompt_file_path is not None:
                prompt_file_path.unlink(missing_ok=True)

        try:
            data = report.read_bytes() if report.is_file() else b""
            if result["exit_code"] == 0:
                if data.strip():
                    report.replace(output)
                    result.update(output_bytes=len(data), output_sha256=hashlib.sha256(data).hexdigest())
                else:
                    result.update(error="empty_output")
        except OSError as exc:
            result.setdefault("error", str(exc))
    text = data.decode("utf-8-sig", errors="replace")
    if audit:
        try:
            _record_audit(m, result, text, base, refs)
        except (OSError, ValueError) as exc:
            result.setdefault("error", str(exc))
            result["review_disposition"] = build_review_disposition(
                pr_id=m.source_pr, reviewed_sha=refs[0], base_sha=refs[1],
                base_ref=base, parsed={"verdict": "UNKNOWN"},
                exit_code=result.get("exit_code", 1), error=str(result.get("error") or exc),
            )
            result["compiled_tablet_ids"] = []
    elif text:
        verdict = parse_astra_audit_report(text)["verdict"]
        if verdict != "UNKNOWN" or _VERDICT_HEADER.search(text):
            result["verdict"] = verdict
    result["ok"] = "error" not in result
    effective = result["ok"] and (not audit or result.get("verdict") in ("PASS", "FAIL"))
    _emit(ledger, "effective" if effective else "terminal_run", execution_id, result, parent)
    return result


def _is_dependency_satisfied(dep_result: Mapping[str, Any]) -> bool:
    if dep_result.get("ok") is not True or dep_result.get("exit_code") != 0:
        return False
    verdict = dep_result.get("verdict")
    if dep_result.get("mode") in _VERDICT_MODES:
        return verdict == "PASS"
    return verdict in (None, "", "PASS")


def run_astra_pool(
    missions: Sequence[AstraMissionSpec], *, repo_root: str | Path,
    dry_run: bool = False, max_concurrency: int | None = None, wave_id: str = "",
    _issue_pr_receipt: bool = False, live_jev: bool | str = "auto",
) -> dict[str, Any]:
    """Validate the whole batch, then run DAG waves and return results in manifest order."""
    if not missions:
        raise ValueError("Expected at least one mission")
    if _issue_pr_receipt and (len(missions) != 1 or missions[0].mode != "audit"):
        raise ValueError("PR receipt issuance is restricted to a single read-only audit mission")
    if max_concurrency is not None and (type(max_concurrency) is not int or max_concurrency <= 0):
        raise ValueError("max_concurrency must be a positive integer")
    root = Path(repo_root).resolve()
    wave_id = resolve_active_wave_id(root, wave_id)
    portable = load_plugin_script("invoke_astra_portable")
    jobs = _plan(missions, root, portable)
    deps_by_slot = _validate_dependencies(jobs)
    if dry_run:
        return {"ok": True, "dry_run": True, "wave_id": wave_id, "missions": [
            dict(slot=m.slot, mode=m.mode, cwd=str(m.cwd), output_path=str(m.output_path),
                 model=m.model, effort=m.effort, owned_globs=list(m.owned_globs),
                 depends_on=list(deps_by_slot[m.slot]), timeout_s=m.timeout_s)
            for m in jobs
        ]}

    exe = portable.discover_codex_exe().resolve()
    ledger = root / ".ops/capability_ledger.jsonl"
    results: dict[str, dict[str, Any]] = {}
    remaining = {job.slot: job for job in jobs}
    active: dict[Any, str] = {}
    limited = False
    # ThreadPoolExecutor creates threads lazily. Only submit ready jobs for the
    # current headroom so a 429 can stop admission and dependencies run in DAG order.
    with ThreadPoolExecutor(max_workers=max_concurrency or len(jobs)) as pool:
        while True:
            progressed = True
            while progressed:
                progressed = False
                for slot in list(remaining):
                    failed_deps = [
                        dep for dep in deps_by_slot[slot]
                        if dep in results and not _is_dependency_satisfied(results[dep])
                    ]
                    if failed_deps:
                        job = remaining.pop(slot)
                        results[slot] = dict(
                            slot=slot,
                            mode=job.mode,
                            ok=False,
                            skipped=True,
                            depends_on=list(deps_by_slot[slot]),
                            error=f"prerequisite failed: {', '.join(failed_deps)}",
                        )
                        progressed = True

            capacity = resolve_adaptive_concurrency()["effective_concurrency"]
            limit = min(capacity, max_concurrency or len(jobs))
            if not limited and len(active) < limit:
                ready = [
                    job for job in remaining.values()
                    if all(dep in results and _is_dependency_satisfied(results[dep]) for dep in deps_by_slot[job.slot])
                ]
                for job in ready:
                    if len(active) >= limit:
                        break
                    remaining.pop(job.slot)
                    future = pool.submit(
                        _run_one, job, portable, exe, ledger, wave_id,
                        issue_pr_receipt=_issue_pr_receipt, live_jev=live_jev,
                    )
                    active[future] = job.slot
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
    for slot in list(remaining):
        results[slot] = dict(slot=slot, ok=False, error="deferred_after_429")
    return {"ok": all(r["ok"] for r in results.values()), "dry_run": False, "wave_id": wave_id,
            "missions": [results[m.slot] for m in jobs]}


def audit_pr_worktree(
    cwd: str | Path, *, base: str = "origin/main", effort: str = "high",
    model: str | None = None, timeout_s: int = 480, source_pr: str = "#0",
    wave_id: str = "", compile_scars: bool = True, live_jev: bool | str = "auto",
) -> dict[str, Any]:
    """Run the read-only PR gate. Only a successful PASS can clear it."""
    root = Path(cwd).resolve()
    head_sha, base_sha = _audit_refs(root, base)
    if not head_sha or not base_sha:
        raise ValueError(f"No merge base for {base} and HEAD in {root}")
    merge_base_sha = _git_sha(root, "merge-base", base, "HEAD") or base_sha
    wave_id = resolve_active_wave_id(root, wave_id)
    mission = AstraMissionSpec(
        slot="audit-pr", mode="audit", cwd=".", effort=effort, timeout_s=timeout_s,
        model=_default_model() if not model or model == "default" else model,
        source_pr=source_pr, compile_scars=compile_scars,
        prompt=(
            f"Inspect git diff {base}...HEAD -- for correctness, regressions and missing tests. "
            "Cite exact file:line evidence and give concrete counterexamples for each "
            "[P0] or [P1] finding. List one finding per numbered item. "
            "Start with Verdict: ERROR if the diff cannot be read. Otherwise start with "
            "Verdict: FAIL for any P0 or P1 findings, or Verdict: PASS. "
            "On the next line write diff_verified: true only if the diff succeeded, else diff_verified: false."
        ),
    )
    pool = run_astra_pool(
        [mission], repo_root=root, wave_id=wave_id,
        _issue_pr_receipt=True, live_jev="auto" if live_jev is None else live_jev,
    )
    result = pool["missions"][0]
    verdict = result.get("verdict", "UNKNOWN")
    receipt = result.get("astra_receipt", {})
    if receipt and (
        receipt["head_sha"] != head_sha
        or receipt["base_sha"] != base_sha
        or receipt.get("merge_base_sha", merge_base_sha) != merge_base_sha
    ):
        raise ValueError("Audit refs changed during dispatch")
    return dict(
        ok=pool["ok"] and verdict == "PASS", verdict=verdict, head_sha=head_sha,
        base_sha=base_sha, merge_base_sha=merge_base_sha, base_ref=base,
        p0_count=result.get("p0_count", 0),
        p1_count=result.get("p1_count", 0), p2_count=result.get("p2_count", 0),
        findings=result.get("findings", []), astra_receipt_path=result.get("astra_receipt_path"),
        astra_receipt=receipt, scar_compilation=result.get("scar_compilation"),
        review_disposition=result.get("review_disposition"),
        compiled_tablet_ids=result.get("compiled_tablet_ids", []),
        wave_id=wave_id, missions=pool["missions"],
    )


def audit_wave_plan_framing(
    *,
    repo_root: str | Path,
    plan_text: str,
    wave_id: str = "",
    files: Sequence[str] = (),
    live_jev: bool | str = "auto",
    receipt_path: str | Path | None = None,
    codex_runner: Any = None,
    jev_gates_module: Any = None,
    portable_module: Any = None,
) -> dict[str, Any]:
    """Dispatch a bounded 1-pass cross-family framing-challenge audit for a wave plan."""
    from fractalpus.quality.astra_framing_auditor import (
        DEFAULT_LIVE_JEV_MODE,
        MAX_FRAMING_AUDIT_PASSES,
        audit_wave_plan,
    )

    root = Path(repo_root).resolve()
    resolved_wave_id = resolve_active_wave_id(root, wave_id)
    resolved_live = DEFAULT_LIVE_JEV_MODE if live_jev is None else live_jev
    result = audit_wave_plan(
        wave_id=resolved_wave_id,
        plan_text=plan_text,
        repo_root=root,
        files=files,
        live_jev=resolved_live,
        max_passes=MAX_FRAMING_AUDIT_PASSES,
        receipt_path=receipt_path,
        codex_runner=codex_runner,
        jev_gates_module=jev_gates_module,
        portable_module=portable_module,
    )
    return result.to_dict()
