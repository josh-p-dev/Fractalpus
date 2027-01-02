"""Layer 1 cell: git diff discovery, removed-target detection, ledger receipt emission."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from .blood_native_cell import _strip_blood_comments
from .policy_constants_cell import (
    _BLOOD_DEP_PATH_RE,
    _BLOOD_MEMBERS_RE,
    _BLOOD_QUOTED_RE,
    _HOOK_PY_PATH_RE,
    _norm_path,
)


def _git_changed_files(repo_root: Path, diff_base: str) -> tuple[dict[str, str], str | None]:
    """Return ({rel_path: status 'A'|'M'|...}, error_or_None) across base...HEAD + working tree."""
    status_map: dict[str, str] = {}

    def _run_git(args: list[str]) -> subprocess.CompletedProcess[str] | None:
        try:
            return subprocess.run(
                ["git", *args],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
                creationflags=(
                    getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                    if sys.platform == "win32"
                    else 0
                ),
            )
        except (OSError, subprocess.SubprocessError):
            return None

    proc = _run_git(["diff", "--name-status", f"{diff_base}...HEAD"])
    if proc is None:
        return {}, "git executable unavailable"
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or "").strip().splitlines()
        return {}, msg[0] if msg else f"git diff failed for {diff_base}"

    def _parse_name_status(output: str) -> None:
        for line in output.splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            code = parts[0].strip()
            path = _norm_path(parts[-1].strip())
            if code.startswith("D"):
                status_map.pop(path, None)
            elif code.startswith("A"):
                status_map[path] = "A"
            elif path not in status_map:
                status_map[path] = "M"

    _parse_name_status(proc.stdout)
    for extra in (["diff", "--name-status", "--cached"], ["diff", "--name-status"]):
        p2 = _run_git(extra)
        if p2 is None:
            return {}, f"git {' '.join(extra)} unavailable"
        if p2.returncode != 0:
            msg = (p2.stderr or p2.stdout or "").strip().splitlines()
            return {}, msg[0] if msg else f"git {' '.join(extra)} failed"
        _parse_name_status(p2.stdout)

    untracked = _run_git(["ls-files", "--others", "--exclude-standard"])
    if untracked is None:
        return {}, "git ls-files unavailable"
    if untracked.returncode != 0:
        msg = (untracked.stderr or untracked.stdout or "").strip().splitlines()
        return {}, msg[0] if msg else "git ls-files failed"
    for raw in untracked.stdout.splitlines():
        p = _norm_path(raw.strip())
        if p:
            status_map[p] = "A"

    return status_map, None


def _discover_removed_wiring_targets(
    repo_root: Path,
    diff_base: str,
    changed_status: dict[str, str],
) -> tuple[set[str], set[str]]:
    """Detect existing Python organs or Blood crates whose wiring was removed in this diff."""
    py_recheck: set[str] = set()
    blood_recheck: set[str] = set()

    def _run_git(args: list[str]) -> str:
        try:
            proc = subprocess.run(
                ["git", *args],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
                creationflags=(
                    getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                    if sys.platform == "win32"
                    else 0
                ),
            )
            return proc.stdout if proc.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""

    # 1) Removed Python imports or hooks.json entries across committed + staged + unstaged diffs.
    py_or_hook_changed = any(
        p == "hooks.json" or p.endswith(".py") for p in changed_status
    )
    if py_or_hook_changed:
        diff_chunks = [
            _run_git(["diff", "--unified=0", f"{diff_base}...HEAD", "--", "*.py", "hooks.json"]),
            _run_git(["diff", "--unified=0", "--cached", "--", "*.py", "hooks.json"]),
            _run_git(["diff", "--unified=0", "--", "*.py", "hooks.json"]),
        ]
        removed_hooks: set[str] = set()
        imp_re = re.compile(
            r"\b(?:from|import)\s+(fractalpus(?:\.[A-Za-z_][A-Za-z0-9_]*)+)"
            r"|import_module\s*\(\s*['\"](fractalpus(?:\.[A-Za-z_][A-Za-z0-9_]*)+)['\"]"
        )
        for chunk in diff_chunks:
            for line in chunk.splitlines():
                if not line.startswith("-") or line.startswith("---"):
                    continue
                body = line[1:]
                for m in imp_re.finditer(body):
                    mod = m.group(1) or m.group(2)
                    if mod:
                        py_recheck.add(mod)
                for hm in _HOOK_PY_PATH_RE.finditer(body.replace("\\", "/")):
                    removed_hooks.add(_norm_path(hm.group(1)))
        for hook_rel in removed_hooks:
            hook_path = repo_root / hook_rel
            if hook_path.is_file():
                try:
                    hsrc = hook_path.read_text(encoding="utf-8", errors="ignore")
                    for m in imp_re.finditer(hsrc):
                        mod = m.group(1) or m.group(2)
                        if mod:
                            py_recheck.add(mod)
                except OSError:
                    pass

    # 2) Blood manifests/CLI edits: compare base workspace.blood & cli/package.blood vs HEAD.
    blood_wiring_touched = any(
        p == "fractalpus-native/workspace.blood"
        or p.startswith("fractalpus-native/cli/")
        or p.endswith("/package.blood")
        for p in changed_status
    )
    if blood_wiring_touched:
        base_ws = _strip_blood_comments(_run_git(["show", f"{diff_base}:fractalpus-native/workspace.blood"]))
        m = _BLOOD_MEMBERS_RE.search(base_ws)
        if m:
            for raw_member in _BLOOD_QUOTED_RE.findall(m.group(1)):
                norm = _norm_path(raw_member)
                blood_recheck.add("." if norm in {"", "."} else norm)
        base_cli_pkg = _strip_blood_comments(
            _run_git(["show", f"{diff_base}:fractalpus-native/cli/package.blood"])
        )
        for _dep_name, dep_path in _BLOOD_DEP_PATH_RE.findall(base_cli_pkg):
            rel_dir = _norm_path(dep_path.removeprefix("../"))
            if rel_dir:
                blood_recheck.add(rel_dir)

    return py_recheck, blood_recheck


def _read_invoked_counts(repo_root: Path) -> dict[str, int]:
    ledger_path = repo_root / ".ops" / "capability_ledger.jsonl"
    counts: dict[str, int] = defaultdict(int)
    if not ledger_path.is_file():
        return counts
    try:
        with ledger_path.open("r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                prov = ev.get("provenance")
                if isinstance(prov, str) and prov in {"dry_run", "synthetic_test"}:
                    continue
                state = str(ev.get("state") or ev.get("event_type") or "").lower()
                if state in {"invoked", "executed"}:
                    oid = str(ev.get("organ_id") or ev.get("capability_id") or "").strip()
                    if oid:
                        counts[oid] += 1
    except OSError:
        return counts
    return counts


def _emit_gate_ledger_receipt(
    repo_root: Path,
    *,
    passed: bool,
    violations_blocked: int,
    mode: str,
    latency_ms: float,
) -> None:
    ops_dir = repo_root / ".ops"
    if not ops_dir.is_dir():
        return
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            "organ:must_be_wired_gate",
            phase="ci_gate",
            invoked=True,
            effective=True,
            latency_ms=latency_ms,
            detail={
                "mode": mode,
                "passed": passed,
                "violations_blocked": violations_blocked,
            },
            ops_dir=ops_dir,
            kind="ci_gate",
        )
        return
    except (ImportError, OSError, RuntimeError, ValueError, TypeError):
        pass  # Fall through to pure-stdlib ledger fallback below.
    # Pure-stdlib fallback (python -I / PYTHONPATH="" safe)
    try:
        ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        exec_id = uuid.uuid4().hex
        base = {
            "schema_version": "1.0",
            "execution_id": exec_id,
            "capability_id": "organ:must_be_wired_gate",
            "organ_id": "organ:must_be_wired_gate",
            "kind": "ci_gate",
            "phase": "ci_gate",
            "ts_utc": ts,
            "timestamp_utc": ts,
            "provenance": "live_execution",
            "latency_ms": round(latency_ms, 3),
            "tokens_saved_est": 0,
            "cost_usd_saved": 0.0,
            "detail": {
                "mode": mode,
                "passed": passed,
                "violations_blocked": violations_blocked,
            },
        }
        rows = [
            {**base, "event_id": uuid.uuid4().hex, "event_type": "invoked", "state": "invoked"},
            {**base, "event_id": uuid.uuid4().hex, "event_type": "effective", "state": "effective"},
        ]
        with (ops_dir / "capability_ledger.jsonl").open("a", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, separators=(",", ":")) + "\n")
    except OSError:
        return
