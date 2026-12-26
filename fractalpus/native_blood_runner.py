"""Discover, audit and exercise the immediate members of fractalpus-native.

Timings are single end-to-end subprocess measurements. The Python CLI provides
a cold-start reference, not a throughput comparison with the compiler.
"""

from __future__ import annotations

import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

_PROJECT = Path(__file__).resolve().parents[1]
_TOOLCHAIN = _PROJECT / "fractalpus-native" / "toolchain"
_LITERALS = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*.*?\*/', re.DOTALL)
_HAZARDS = re.compile(r"\bstd\s*\.\s*(Unsafe|SecureMap)\b")


def discover_crates(repo_root: Path | str) -> list[Path]:
    """Return sibling crates in stable order, including libraries without main."""
    native = Path(repo_root).resolve() / "fractalpus-native"
    if not native.is_dir():
        return []
    crates = []
    for path in sorted(native.iterdir()):
        if not path.is_dir():
            continue
        if any((path / name).is_file() for name in ("package.blood", "blood.toml", "main.blood")):
            crates.append(path)
        elif path.name != "toolchain" and any(p.is_file() for p in path.rglob("*.blood")):
            # toolchain/version.blood belongs to the workspace root package.
            crates.append(path)
    return crates


def audit_crate(crate: Path) -> dict[str, Any]:
    """Scan even nested packages, distinguishing intentionally failing test programs."""
    violations = []
    fixtures = []
    secure_maps = 0
    files = sorted(p for p in crate.rglob("*.blood") if p.is_file())
    for source in files:
        rel = source.relative_to(crate)
        text = source.read_text(encoding="utf-8")
        code = _LITERALS.sub(lambda m: " " + "\n" * m[0].count("\n"), text)
        negative = (
            rel.parts[0] in {"neg_compile_test", "negative_compile"}
            and (source.parent / "package.blood").is_file()
        )
        for match in _HAZARDS.finditer(code):
            if match[1] == "SecureMap":
                secure_maps += 1
            else:
                location = {"file": rel.as_posix(), "line": code.count("\n", 0, match.start()) + 1}
                (fixtures if negative else violations).append(location)
    return {
        "files_scanned": len(files),
        "secure_map_hits": secure_maps,
        "unsafe_violations": violations,
        "negative_fixture_hits": fixtures,
    }


def resolve_blood_binary(repo_root: Path | str) -> Path | None:
    """Prefer explicit overrides and local installs. Never import code from --repo-root."""
    local = Path(repo_root).resolve() / "fractalpus-native" / "toolchain"
    bootstrap = _TOOLCHAIN / "bootstrap_blood.py"
    helper = runpy.run_path(str(bootstrap)) if bootstrap.is_file() else {}
    version = local / "BLOOD_VERSION"
    lock = local / "toolchain.lock.json"
    if helper and (version.is_file() or lock.is_file()):
        pin = helper["read_pinned_version"](version, lock)
    elif helper:
        pin = helper["read_pinned_version"]()
    elif version.is_file():
        pin = version.read_text(encoding="utf-8").strip()
    elif lock.is_file():
        pin = json.loads(lock.read_text(encoding="utf-8")).get("version")
    else:
        pin = None

    override = os.environ.get("FRACTALPUS_BLOOD_BIN") or os.environ.get("BLOOD_BIN")
    resolved = (
        helper["_resolve_blood_bin"](override) if helper else override or shutil.which("blood")
    )
    candidates = [resolved] if override else []
    for directory in (local, local / "bin"):
        candidates.extend([directory / "blood", directory / "blood.exe"])
    candidates.extend([shutil.which("blood") if override else resolved, shutil.which("blood.exe")])
    if os.name == "nt":
        # Same off-PATH installation used by the native integration suites.
        ops = Path(os.environ.get("FRACTALPUS_OPS_ROOT", "D:/Fractalpus-ops"))
        candidates.append(ops / "research/blood/l2_b/bin/bin/blood.exe")

    errors = []
    for candidate in dict.fromkeys(candidates):
        if not candidate:
            continue
        exe = shutil.which(str(candidate))
        if not exe:
            continue
        probe = _measure([str(Path(exe).resolve()), "--version"], _PROJECT)
        words = (probe.get("stdout") or probe["stderr"]).split()
        if probe["returncode"] == 0 and words[:1] == ["blood"] and (not pin or words[1:2] == [pin]):
            return Path(exe).resolve()
        errors.append(f"{exe}: {probe.get('stderr') or probe.get('stdout')}")
    if errors:
        raise ValueError(f"No usable Blood compiler (pin {pin}): " + ", ".join(errors))
    return None


def _measure(argv: list[str], cwd: Path) -> dict[str, Any]:
    env = os.environ.copy()
    if os.name == "nt" and not shutil.which("clang"):
        llvm = Path(env.get("ProgramFiles", "C:/Program Files")) / "LLVM" / "bin"
        if (llvm / "clang.exe").is_file():
            env["PATH"] = str(llvm) + os.pathsep + env.get("PATH", "")
    start = time.perf_counter_ns()
    try:
        proc = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        return {"argv": argv, "returncode": None, "latency_ms": None, "stderr": str(exc)}
    elapsed = (time.perf_counter_ns() - start) / 1_000_000
    return {
        "argv": argv,
        "returncode": proc.returncode,
        "latency_ms": elapsed,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }


def _startup_args(main: Path) -> list[str]:
    """Use advertised read-only commands for dispatchers without --version."""
    source = main.read_text(encoding="utf-8")
    if 'cmd == "version"' in source:
        return ["version"]
    if 'cmd == "packs"' in source:
        return ["packs", "list"]
    return ["--version"]


def _exercise(
    crate: Path,
    blood: Path,
    db: Path,
    output: Path,
    *,
    verify: bool,
    compile: bool,
    prune_cache: bool,
) -> dict[str, Any]:
    db.mkdir(parents=True, exist_ok=True)
    if db.resolve() != db:
        raise ValueError(f"Aliased Blood database: {db}")
    steps: dict[str, Any] = {}

    def run(name: str, *args: str) -> bool:
        steps[name] = _measure([str(blood), "--db", str(db), *args], crate)
        return steps[name]["returncode"] == 0

    try:
        if not run("check", "check"):
            return steps
        if verify and not run("test", "test"):
            return steps
        main = crate / "main.blood"
        if compile and main.is_file():
            output.mkdir(parents=True, exist_ok=True)
            dest = output / (crate.name + (".exe" if os.name == "nt" else ""))
            # Never benchmark a stale artifact or publish a partial build.
            with tempfile.TemporaryDirectory(dir=output) as staging:
                binary = Path(staging) / dest.name
                if run("build", "build", "--release", "-o", str(binary)):
                    steps["execute"] = _measure([str(binary), *_startup_args(main)], crate)
                    if steps["execute"]["returncode"] == 0:
                        binary.replace(dest)
                        steps["build"]["artifact"] = str(dest)
    finally:
        if prune_cache:
            run("prune", "cache", "prune")
    return steps


def _record(path: Path, report: dict[str, Any]) -> None:
    from fractalpus.smartscripts.recorder import emit_capability_ledger_event

    detail = {k: report[k] for k in ("status", "crate_count", "latency_ms", "blood_bin")}
    detail["scope"] = "native" if report["python_cli_startup"] else "static_audit"
    detail["checked_count"] = sum(
        row["steps"].get("check", {}).get("returncode") == 0 for row in report["crates"]
    )
    execution_id = uuid.uuid4().hex
    parent = None
    states = ["available", "enabled", "invoked", "effective" if report["ok"] else "terminal_run"]
    for state in states:
        event = emit_capability_ledger_event(
            path,
            capability_id="blood-bench",
            kind="cli",
            state=state,
            detail=detail,
            execution_id=execution_id,
            parent_event_id=parent,
        )
        parent = event["event_id"]


def run_blood_bench(
    repo_root: Path | str = ".",
    *,
    compile: bool = False,
    verify: bool = False,
    record_ledger: bool = False,
    prune_cache: bool = False,
    db_root: Path | str | None = None,
) -> dict[str, Any]:
    """Always audit and check. Verification adds tests, compilation adds startup probes."""
    start = time.perf_counter_ns()
    root = Path(repo_root).resolve()
    ops = root / ".ops"
    cache = Path(
        db_root or os.environ.get("FRACTALPUS_BLOOD_DB_ROOT") or ops / "blood_db"
    ).resolve()
    crates = discover_crates(root)
    rows = []
    errors = []
    try:
        blood = resolve_blood_binary(root)
    except ValueError as exc:
        blood = None
        errors.append(str(exc))
    for crate in crates:
        db = cache / crate.name
        row: dict[str, Any] = {"name": crate.name, "db": str(db), "steps": {}}
        rows.append(row)
        try:
            audit = row["audit"] = audit_crate(crate)
            if audit["unsafe_violations"]:
                row["status"] = "unsafe"
            elif blood is None:
                row["status"] = "blood_unavailable"
            else:
                steps = row["steps"] = _exercise(
                    crate,
                    blood,
                    db,
                    ops / "native_bin",
                    verify=verify,
                    compile=compile,
                    prune_cache=prune_cache,
                )
                row["status"] = (
                    "ok" if all(s["returncode"] == 0 for s in steps.values()) else "failed"
                )
        except (OSError, ValueError) as exc:
            row.update(status="failed", error=str(exc))
    baseline = None
    if any(row["steps"] for row in rows):
        baseline = _measure([sys.executable, "-B", "-m", "fractalpus", "--version"], _PROJECT)
        if baseline["returncode"] != 0:
            errors.append("Python CLI baseline failed")
        elif baseline["latency_ms"] > 0:
            for row in rows:
                probe = row["steps"].get("execute")
                if probe and probe["returncode"] == 0:
                    probe["fraction_of_python_startup"] = (
                        probe["latency_ms"] / baseline["latency_ms"]
                    )
    if not rows:
        status = "no_crates"
    elif errors or any(row["status"] in {"unsafe", "failed"} for row in rows):
        status = "failed"
    else:
        status = "ok" if blood else "blood_unavailable"
    report = {
        "status": status,
        "ok": status == "ok"
        or (status == "blood_unavailable" and verify and not (compile or prune_cache)),
        "blood_bin": str(blood) if blood else None,
        "crate_count": len(rows),
        "crates": rows,
        "python_cli_startup": baseline,
        "errors": errors,
        "latency_ms": (time.perf_counter_ns() - start) / 1_000_000,
    }
    if record_ledger:
        _record(ops / "capability_ledger.jsonl", report)
    return report
