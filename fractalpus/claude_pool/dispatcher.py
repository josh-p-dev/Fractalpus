"""Run disjoint headless Claude missions with adaptive OS headroom concurrency.

Ownership names are relative to each checkout and compared across lanes before
dispatch. Writable ``challenger`` lanes require disjoint ``owned_globs``; any
overlap fails closed with a ``ValueError`` conflict report.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path
from types import ModuleType
from typing import Any

from fractalpus._paths import load_plugin_script
from fractalpus.board_cells.glob_overlap import globs_may_overlap as globs_intersect
from fractalpus.board_cells.glob_overlap import (
    normalize_owned_glob as normalize_repo_glob,
)
from fractalpus.infra.subprocess_util import headless_subprocess_kwargs
from fractalpus.smartscripts.dag import resolve_adaptive_concurrency

_WIN32_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
_VALID_MODES = {"audit", "review", "challenger"}
_VERDICT_MODES = {"challenger", "audit", "review"}

_OPENING_PASS = re.compile(r"^(?:#+\s*)?verdict\s*:\s*pass\.?$", re.IGNORECASE)
_VERDICT = re.compile(
    r"^(?:verdict\s*[:\-–—]\s*)?(pass|fail|block\s+merge|unknown|error)\b"
    r"(?=\s*(?:$|[.:,!\-–—(]))",
    re.IGNORECASE,
)
_SUMMARY = re.compile(r"\b(P[012])\s*[:=]\s*(\d+)\b|\b(\d+)\s+(P[012])\b", re.IGNORECASE)
_SEVERITY = re.compile(r"^\[?(P[012])\b\]?\s*[:\-–—]?\s*(.*)", re.IGNORECASE)
_PATH = re.compile(r"(?<![\w./])(?:[\w.*?-]+/)*[\w.*?-]+\.[a-zA-Z]\w*(?=[:#\s,;|)\]]|$)")


@dataclass(frozen=True)
class ClaudeMissionSpec:
    slot: str
    mode: str
    cwd: str | Path = "."
    prompt: str = ""
    model: str = "default"
    effort: str = "auto"
    owned_globs: Sequence[str] = ()
    output_path: str | Path | None = None
    timeout_s: int = 480
    source_pr: str = "#0"
    compile_scars: bool = True
    depends_on: list[str] = field(default_factory=list)


def parse_mission_spec(raw: Mapping[str, Any], *, index: int | None = None) -> ClaudeMissionSpec:
    """Parse a manifest entry into ``ClaudeMissionSpec``, supporting id/mission_id aliases."""
    label = f"missions[{index}]" if index is not None else "mission"
    if not isinstance(raw, Mapping):
        raise TypeError(f"{label}: expected a JSON object")

    alias_keys = ("slot", "id", "mission_id")
    provided: list[tuple[str, str]] = []
    for key in alias_keys:
        if key not in raw or raw[key] is None:
            continue
        val = raw[key]
        if not isinstance(val, str) or not val.strip():
            raise ValueError(
                f"{label}: invalid {key!r} value {val!r}; accepted identifier keys: "
                "slot, id, mission_id"
            )
        provided.append((key, val.strip()))

    if not provided:
        raise ValueError(
            f"{label}: missing required lane identifier; accepted keys: slot, id, mission_id"
        )

    distinct_values = {val for _, val in provided}
    if len(distinct_values) > 1:
        detail = ", ".join(f"{k}={v!r}" for k, v in provided)
        raise ValueError(f"{label}: conflicting identifier keys ({detail})")

    slot_value = provided[0][1]
    raw_cwd = raw.get("cwd")
    cwd_value: str | Path = (
        "." if raw_cwd is None or (isinstance(raw_cwd, str) and not raw_cwd.strip()) else raw_cwd
    )

    kwargs = {k: v for k, v in raw.items() if k not in (*alias_keys, "cwd")}
    return ClaudeMissionSpec(slot=slot_value, cwd=cwd_value, **kwargs)


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = (
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    )


def _probe_windows_memory_bytes() -> tuple[int, int] | None:
    """Return ``(available_bytes, total_bytes)`` via Win32 ``GlobalMemoryStatusEx``."""
    if os.name != "nt":
        return None
    try:
        status = _MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        if not kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return None
        avail = int(status.ullAvailPhys)
        total = int(status.ullTotalPhys)
        if avail > 0 and total > 0:
            return (avail, total)
        return None
    except (OSError, AttributeError, ValueError, TypeError):
        return None


def _resolve_pool_headroom(requested_concurrency: int | None = None) -> dict[str, Any]:
    """Resolve adaptive OS RAM/CPU headroom, populating Windows RAM via GlobalMemoryStatusEx."""
    raw = dict(resolve_adaptive_concurrency(requested=requested_concurrency))
    headroom = dict(raw["headroom"]) if isinstance(raw.get("headroom"), Mapping) else {}
    ram_avail = headroom.get("ram_available_bytes", raw.get("ram_available_bytes"))
    ram_total = headroom.get("ram_total_bytes", raw.get("ram_total_bytes"))
    lacked_ram = ram_avail is None or ram_total is None

    if os.name == "nt" and lacked_ram:
        probed = _probe_windows_memory_bytes()
        if probed is not None:
            probed_avail, probed_total = probed
            if ram_avail is None:
                ram_avail = probed_avail
            if ram_total is None:
                ram_total = probed_total

    if ram_avail is not None:
        headroom["ram_available_bytes"] = int(ram_avail)
        raw["ram_available_bytes"] = int(ram_avail)
    if ram_total is not None:
        headroom["ram_total_bytes"] = int(ram_total)
        raw["ram_total_bytes"] = int(ram_total)

    if requested_concurrency is None and lacked_ram and ram_avail is not None:
        cpu_count = max(
            1, int(headroom.get("cpu_count") or raw.get("cpu_count") or os.cpu_count() or 1)
        )
        ram_budget = max(1, int(ram_avail) // (256 * 1024 * 1024))
        effective = max(1, min(cpu_count, ram_budget))
        raw["effective_concurrency"] = effective
        raw["concurrency"] = effective
        headroom["effective_concurrency"] = effective
        headroom["concurrency"] = effective

    raw["headroom"] = headroom
    return raw


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _load_portable_claude() -> ModuleType | None:
    try:
        return load_plugin_script("invoke_claude_portable")
    except (ImportError, FileNotFoundError, OSError):
        return None


def _discover_claude_cli(portable: ModuleType | None = None) -> str | None:
    mod = portable if portable is not None else _load_portable_claude()
    if mod is not None and hasattr(mod, "discover_claude_cli"):
        try:
            exe = mod.discover_claude_cli()
            return str(exe) if exe else None
        except (FileNotFoundError, OSError, RuntimeError):
            pass
    return shutil.which("claude")


def claude_pool_status() -> dict[str, Any]:
    """Report local Claude CLI availability and OS RAM/CPU concurrency headroom."""
    portable = _load_portable_claude()
    exe = _discover_claude_cli(portable)
    headroom = _resolve_pool_headroom()
    return {
        "ok": True,
        "claude_available": bool(exe),
        "claude_cli": exe,
        "portable_bridge_loaded": portable is not None,
        "backend": "invoke_claude_portable" if portable is not None else "stdlib_claude_p",
        **headroom,
    }


def claude_pool_explain() -> dict[str, Any]:
    """Return a concise overview of claude-pool invariants."""
    return {
        "ok": True,
        "command": "claude-pool",
        "what": (
            "Dispatches disjoint headless Claude audit, review, and challenger missions "
            "from a JSON manifest or PR diff."
        ),
        "how": (
            "Validates unique lane identifiers (slot, id, or mission_id), fences writable "
            "challenger owned_globs to fail closed on overlap, schedules DAG waves under "
            "adaptive OS RAM/CPU headroom (zero invented caps), and compiles [P0]/[P1]/[P2] "
            "findings into Auto-Scar records."
        ),
        "why": (
            "Parallelizes independent Claude reviews safely across worktrees without "
            "clobbering shared files or overloading host memory."
        ),
        "modes": sorted(_VALID_MODES),
        "subcommands": ["status", "audit-pr", "run", "explain"],
        "concurrency_policy": "adaptive_os_ram_cpu_headroom",
        "invented_caps": False,
        "disjoint_fencing": (
            "Writable challenger lanes must declare owned_globs; any overlap across lanes "
            "fails closed with ValueError via fractalpus.board_cells.glob_overlap."
        ),
        "auto_scar_compilation": (
            "Parses [P0]/[P1]/[P2] findings from lane output into structured Auto-Scar records."
        ),
        "backend_preference": ["invoke_claude_portable", "stdlib_claude_p"],
    }


def _finding(severity: str, lines: list[str]) -> dict[str, Any]:
    text = "\n".join(lines).strip()
    title, *examples = re.split(r"\bcounterexample\s*[:\-]", text, maxsplit=1, flags=re.IGNORECASE)
    return {
        "severity": severity,
        "title": title.splitlines()[0].strip(" -|") if title else severity,
        "counterexample": examples[0].strip() if examples else text,
        "affected_paths": list(dict.fromkeys(_PATH.findall(text.replace("\\", "/")))),
    }


def parse_claude_audit_report(text: str, *, exit_code: int = 0) -> dict[str, Any]:
    """Parse verdict and [P0]/[P1]/[P2] findings from a Claude lane report."""
    totals = dict.fromkeys(("P0", "P1", "P2"), 0)
    findings: list[dict[str, Any]] = []
    opening = text.lstrip().partition("\n")[0].strip()
    opening_pass = _OPENING_PASS.fullmatch(opening.replace("**", "").replace("__", ""))
    verdicts: set[str] = set()
    severity = ""
    body: list[str] = []
    fence = ""

    def finish() -> None:
        if severity and body:
            findings.append(_finding(severity, body))
        body.clear()

    for raw in text.splitlines():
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
            if re.fullmatch(r"(?:none|no findings|n/a)\.?", line, re.IGNORECASE):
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
    return {
        "verdict": verdict,
        "findings": findings,
        "p0_count": totals["P0"],
        "p1_count": totals["P1"],
        "p2_count": totals["P2"],
    }


def compile_auto_scars(
    text: str,
    *,
    slot: str = "default",
    source_pr: str = "#0",
) -> list[dict[str, Any]]:
    """Compile [P0]/[P1]/[P2] findings from lane output into structured Auto-Scar records."""
    parsed = parse_claude_audit_report(text)
    scars: list[dict[str, Any]] = []
    timestamp = _utc_now_iso()
    for idx, finding in enumerate(parsed["findings"], start=1):
        sev = str(finding.get("severity") or "P2").upper()
        title = str(finding.get("title") or sev)
        digest = hashlib.sha256(
            f"{slot}|{source_pr}|{sev}|{title}".encode()
        ).hexdigest()[:12]
        scars.append(
            {
                "scar_id": f"claude-{digest}-{idx}",
                "severity": sev,
                "title": title,
                "counterexample": str(finding.get("counterexample") or ""),
                "affected_paths": list(finding.get("affected_paths") or []),
                "slot": slot,
                "source_pr": source_pr,
                "source": "claude-pool",
                "timestamp_utc": timestamp,
            }
        )
    return scars


def _normalize(pattern: str) -> str:
    if not isinstance(pattern, str) or pattern.strip().startswith(("/", "\\")):
        raise ValueError(f"Expected a relative ownership glob, got {pattern!r}")
    normalized = normalize_repo_glob(pattern)
    return "/".join(part for part in normalized.split("/") if part != ".").casefold()


def _overlap(a: str, b: str) -> bool:
    return (
        a.startswith(b + "/")
        or b.startswith(a + "/")
        or fnmatchcase(a, b)
        or fnmatchcase(b, a)
        or globs_intersect(a, b)
    )


def _validate_dependencies(missions: Sequence[ClaudeMissionSpec]) -> dict[str, list[str]]:
    slot_map = {m.slot.casefold(): m.slot for m in missions}
    deps_by_slot: dict[str, list[str]] = {}
    in_degree: dict[str, int] = {}
    dependents: dict[str, list[str]] = {m.slot: [] for m in missions}
    for m in missions:
        raw_deps = m.depends_on
        if not isinstance(raw_deps, (tuple, list)):
            raise TypeError(f"{m.slot}: depends_on must be a list of slot names")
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


def validate_disjoint_missions(missions: Sequence[ClaudeMissionSpec]) -> None:
    """Reject duplicate slots, invalid dependencies, and overlapping owned_globs."""
    slots: set[str] = set()
    claims: list[tuple[str, str]] = []
    conflicts: list[str] = []
    for m in missions:
        if not isinstance(m.slot, str) or not re.fullmatch(r"[\w-][\w.-]*", m.slot):
            raise ValueError(f"Invalid slot name {m.slot!r}")
        if m.slot.casefold() in slots:
            raise ValueError(f"Duplicate slot {m.slot!r}")
        slots.add(m.slot.casefold())
        if m.mode not in _VALID_MODES:
            raise ValueError(f"{m.slot}: invalid mode {m.mode!r} (expected one of {sorted(_VALID_MODES)})")
        if not isinstance(m.owned_globs, (tuple, list)):
            raise TypeError(f"{m.slot}: owned_globs must be a list of relative patterns")
        if m.mode == "challenger" and not m.owned_globs:
            raise ValueError(f"{m.slot}: a writable challenger mission requires owned_globs")
        for raw in m.owned_globs:
            norm = _normalize(raw)
            for owner, other in claims:
                if owner != m.slot and _overlap(norm, other):
                    conflicts.append(f"{owner} ({other}) <-> {m.slot} ({norm})")
            claims.append((m.slot, norm))
    if conflicts:
        raise ValueError("Ownership overlap conflict(s): " + "; ".join(conflicts))
    _validate_dependencies(missions)


def _run_via_stdlib_claude(
    exe: str,
    m: ClaudeMissionSpec,
    prompt: str,
    *,
    cwd: Path,
) -> tuple[int, str, str, bool]:
    argv = [exe, "-p"]
    if m.model and m.model != "default":
        argv.extend(["--model", m.model])
    prompt_bytes = prompt.encode("utf-8")
    timed_out = False
    with subprocess.Popen(
        argv,
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=os.name != "nt",
        creationflags=(
            subprocess.CREATE_NEW_PROCESS_GROUP | _WIN32_NO_WINDOW if os.name == "nt" else 0
        ),
    ) as proc:
        try:
            stdout_b, stderr_b = proc.communicate(prompt_bytes, timeout=m.timeout_s)
            exit_code = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            exit_code = 124
            proc.kill()
            stdout_b, stderr_b = proc.communicate()
    return (
        exit_code,
        stdout_b.decode("utf-8-sig", errors="replace"),
        stderr_b.decode("utf-8-sig", errors="replace"),
        timed_out,
    )


def _run_one(
    m: ClaudeMissionSpec,
    *,
    portable: ModuleType | None,
    exe: str,
) -> dict[str, Any]:
    cwd = Path(m.cwd)
    output = Path(m.output_path) if m.output_path else cwd / f".ops/claude_pool/{m.slot}.md"
    output.parent.mkdir(parents=True, exist_ok=True)
    execution_id = uuid.uuid4().hex
    prompt = m.prompt
    if m.owned_globs:
        scope = ", ".join(m.owned_globs)
        prompt = f"Owned paths: {scope}. Never edit outside this scope.\n\n{prompt}"

    result: dict[str, Any] = {
        "slot": m.slot,
        "mode": m.mode,
        "model": m.model,
        "effort": m.effort,
        "cwd": str(cwd),
        "output_path": str(output),
        "execution_id": execution_id,
    }
    timed_out = False
    stdout_text = ""
    stderr_text = ""
    exit_code = 1

    if portable is not None and hasattr(portable, "run_claude"):
        result["backend"] = "invoke_claude_portable"
        try:
            resp = portable.run_claude(
                prompt=prompt,
                cwd=cwd,
                model=m.model,
                effort=m.effort,
                timeout_s=m.timeout_s,
                cli_path=exe,
            )
            if isinstance(resp, Mapping):
                exit_code = int(resp.get("exit_code", 0 if resp.get("ok", True) else 1))
                stdout_text = str(resp.get("stdout") or resp.get("output") or "")
                stderr_text = str(resp.get("stderr") or "")
                timed_out = bool(resp.get("timed_out", False))
            else:
                exit_code = 0
                stdout_text = str(resp or "")
        except subprocess.TimeoutExpired:
            exit_code = 124
            timed_out = True
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            stderr_text = str(exc)
            exit_code = 1
    else:
        result["backend"] = "stdlib_claude_p"
        try:
            exit_code, stdout_text, stderr_text, timed_out = _run_via_stdlib_claude(
                exe, m, prompt, cwd=cwd
            )
        except OSError as exc:
            stderr_text = str(exc)
            exit_code = 1

    result["exit_code"] = exit_code
    if timed_out:
        result["timed_out"] = True
        result["error"] = "timeout"
    elif exit_code != 0:
        limited = bool(re.search(r"\b429\b|too many requests|rate limit", stderr_text, re.IGNORECASE))
        result["error"] = "rate_limited" if limited else "claude_failed"
        if stderr_text.strip():
            result["stderr"] = stderr_text.strip()[:500]

    data = stdout_text.encode("utf-8")
    if exit_code == 0 and data.strip():
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=output.parent, delete=False
        ) as stream:
            temp = Path(stream.name)
            stream.write(data)
        try:
            os.replace(temp, output)
            result["output_bytes"] = len(data)
            result["output_sha256"] = hashlib.sha256(data).hexdigest()
        finally:
            temp.unlink(missing_ok=True)
    elif exit_code == 0:
        result.setdefault("error", "empty_output")

    parsed = parse_claude_audit_report(stdout_text, exit_code=exit_code)
    result.update(parsed, findings_count=len(parsed["findings"]))
    if m.compile_scars and parsed["findings"]:
        scars = compile_auto_scars(stdout_text, slot=m.slot, source_pr=m.source_pr)
        result["auto_scars"] = scars
    else:
        result["auto_scars"] = []
    result["ok"] = "error" not in result
    return result


def _is_dependency_satisfied(dep_result: Mapping[str, Any]) -> bool:
    if dep_result.get("ok") is not True or dep_result.get("exit_code") != 0:
        return False
    verdict = dep_result.get("verdict")
    if dep_result.get("mode") in _VERDICT_MODES:
        return verdict == "PASS"
    return verdict in (None, "", "PASS")


def run_claude_pool(
    missions: Sequence[ClaudeMissionSpec],
    *,
    repo_root: str | Path,
    dry_run: bool = False,
    requested_concurrency: int | None = None,
) -> dict[str, Any]:
    """Validate disjoint ownership, then dispatch DAG waves under OS RAM/CPU headroom."""
    if not missions:
        raise ValueError("Expected at least one mission")
    root = Path(repo_root).resolve()
    validate_disjoint_missions(missions)
    deps_by_slot = _validate_dependencies(missions)

    planned: list[ClaudeMissionSpec] = []
    for m in missions:
        if type(m.timeout_s) is not int or m.timeout_s <= 0:
            raise ValueError(f"{m.slot}: timeout_s must be a positive integer")
        if not isinstance(m.prompt, str) or not m.prompt.strip():
            raise ValueError(f"{m.slot}: empty prompt")
        cwd = (root / m.cwd).resolve()
        if not cwd.is_dir():
            raise ValueError(f"{m.slot}: missing working directory {cwd}")
        output = (root / (m.output_path or f".ops/claude_pool/{m.slot}.md")).resolve()
        planned.append(replace(m, cwd=cwd, output_path=output))

    headroom = _resolve_pool_headroom(requested_concurrency=requested_concurrency)
    worker_count = max(
        1, int(headroom.get("effective_concurrency") or headroom.get("concurrency") or os.cpu_count() or 1)
    )
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "concurrency": worker_count,
            "headroom": headroom,
            "missions": [
                {
                    "slot": m.slot,
                    "mode": m.mode,
                    "model": m.model,
                    "effort": m.effort,
                    "cwd": str(m.cwd),
                    "output_path": str(m.output_path),
                    "owned_globs": list(m.owned_globs),
                    "depends_on": list(m.depends_on),
                    "ok": True,
                }
                for m in planned
            ],
        }

    portable = _load_portable_claude()
    exe = _discover_claude_cli(portable)
    if not exe:
        return {
            "ok": False,
            "dry_run": False,
            "error": "claude_cli_not_found",
            "missions": [],
        }

    results_by_slot: dict[str, dict[str, Any]] = {}
    pending = {m.slot: m for m in planned}
    rate_limited = False

    with ThreadPoolExecutor(max_workers=min(worker_count, len(planned))) as pool:
        in_flight: dict[Any, str] = {}
        while pending or in_flight:
            ready = [
                m
                for slot, m in list(pending.items())
                if all(dep in results_by_slot for dep in deps_by_slot[slot])
            ]
            for m in ready:
                if rate_limited:
                    pending.pop(m.slot)
                    results_by_slot[m.slot] = {
                        "slot": m.slot,
                        "mode": m.mode,
                        "ok": False,
                        "error": "deferred_rate_limit",
                        "auto_scars": [],
                    }
                    continue
                if any(
                    not _is_dependency_satisfied(results_by_slot[dep])
                    for dep in deps_by_slot[m.slot]
                ):
                    pending.pop(m.slot)
                    results_by_slot[m.slot] = {
                        "slot": m.slot,
                        "mode": m.mode,
                        "ok": False,
                        "error": "dependency_failed",
                        "auto_scars": [],
                    }
                    continue
                pending.pop(m.slot)
                fut = pool.submit(_run_one, m, portable=portable, exe=exe)
                in_flight[fut] = m.slot
            if not in_flight:
                if pending:
                    for m in list(pending.values()):
                        pending.pop(m.slot)
                        results_by_slot[m.slot] = {
                            "slot": m.slot,
                            "mode": m.mode,
                            "ok": False,
                            "error": "unscheduled",
                            "auto_scars": [],
                        }
                break
            done, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
            for fut in done:
                slot = in_flight.pop(fut)
                res = fut.result()
                results_by_slot[slot] = res
                if res.get("error") == "rate_limited":
                    rate_limited = True

    ordered = [results_by_slot[m.slot] for m in planned]
    all_scars = [scar for res in ordered for scar in (res.get("auto_scars") or [])]
    return {
        "ok": all(res.get("ok") is True for res in ordered),
        "dry_run": False,
        "concurrency": worker_count,
        "headroom": headroom,
        "missions": ordered,
        "auto_scars": all_scars,
        "auto_scars_count": len(all_scars),
    }


def _git_merge_base(cwd: Path, base_ref: str) -> str:
    proc = subprocess.run(
        ["git", "merge-base", base_ref, "HEAD"],
        check=False,
        cwd=cwd,
        capture_output=True,
        text=True,
        **headless_subprocess_kwargs(),
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""
