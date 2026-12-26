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
_COMMENTS = re.compile(r"//[^\n]*|/\*.*?\*/", re.DOTALL)
_BLOOD_DEP_SOURCE = re.compile(r"source\s*:\s*\.Blood\b")
_HAZARDS = re.compile(r"\bstd\s*\.\s*(Unsafe|SecureMap)\b")
_MANIFEST_FILES = ("package.blood", "blood.toml", "main.blood")
_NEGATIVE_FIXTURE_DIRS = {"neg_compile_test", "negative_compile"}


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


def _is_negative_fixture_dir(path: Path) -> bool:
    """Return True if any path segment is a negative-compile fixture directory."""
    return any(part in _NEGATIVE_FIXTURE_DIRS for part in path.parts)


def _has_blood_deps(pkg_dir: Path) -> bool:
    """Return True if pkg_dir has a package.lock or declares .Blood dependencies."""
    if (pkg_dir / "package.lock").is_file():
        return True
    manifest = pkg_dir / "package.blood"
    if manifest.is_file():
        text = _COMMENTS.sub("", manifest.read_text(encoding="utf-8"))
        return bool(_BLOOD_DEP_SOURCE.search(text))
    return False


def _find_fetch_targets(crate: Path) -> list[Path]:
    """Return sorted package directories in crate requiring `blood pkg fetch`."""
    candidates: set[Path] = set()
    for marker in ("package.blood", "package.lock"):
        for path in crate.rglob(marker):
            if path.is_file():
                candidates.add(path.parent)
    targets = []
    for pkg_dir in sorted(candidates, key=lambda p: p.relative_to(crate).as_posix()):
        rel = pkg_dir.relative_to(crate)
        if rel.parts and _is_negative_fixture_dir(rel):
            continue
        if _has_blood_deps(pkg_dir):
            targets.append(pkg_dir)
    return targets


def _discover_child_packages(crate: Path) -> list[Path]:
    """Return direct child packages when crate has no top-level manifest/main."""
    if any((crate / name).is_file() for name in _MANIFEST_FILES):
        return []
    return sorted(
        child
        for child in crate.iterdir()
        if child.is_dir()
        and child.name not in _NEGATIVE_FIXTURE_DIRS
        and (child / "package.blood").is_file()
    )


def _self_test_args(crate: Path) -> list[str] | None:
    """Return self-test CLI args supported by crate's main.blood/router.blood, or None."""
    combined = "\n".join(
        (crate / name).read_text(encoding="utf-8")
        for name in ("main.blood", "router.blood")
        if (crate / name).is_file()
    )
    if "self-test takes no arguments" in combined:
        return ["self-test"]
    if '"self-test"' in combined:
        return ["self-test", "--json"]
    return None


def _supports_self_test(crate: Path) -> bool:
    """Return True if crate's main.blood or router.blood advertises self-test."""
    return _self_test_args(crate) is not None


def _startup_args(main: Path) -> list[str]:
    """Use advertised read-only commands for dispatchers without --version."""
    source = main.read_text(encoding="utf-8")
    router_path = main.parent / "router.blood"
    router = router_path.read_text(encoding="utf-8") if router_path.is_file() else ""
    combined = f"{source}\n{router}"
    if main.parent.name == "cli" or ("version_json" in combined and '"version"' in combined):
        return ["version", "--json"]
    if 'cmd == "version"' in source:
        return ["version"]
    if 'cmd == "packs"' in source:
        return ["packs", "list"]
    if 'sub == "strip-headers"' in source:
        return ["strip-headers", "--headers-json", "{}"]
    if 'cmd == "claim"' in source and '"autoscale"' in source:
        return ["autoscale", "--queue-depth", "0", "--active-shards", "1", "--prs-per-shard", "1"]
    if 'cmd == "decay"' in source and 'cmd == "benchmark"' in source:
        return [
            "decay",
            "--strength",
            "1.0",
            "--created-at",
            "0",
            "--now",
            "0",
            "--ttl",
            "60",
            "--json",
        ]
    return ["--version"]


def _aggregate_steps(subpackages: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Aggregate step dictionaries across child packages of a container crate."""
    step_names: list[str] = []
    for sub in subpackages.values():
        for name in sub["steps"]:
            if name not in step_names:
                step_names.append(name)
    aggregated: dict[str, Any] = {}
    for step_name in step_names:
        child_steps = [
            (name, sub["steps"][step_name])
            for name, sub in subpackages.items()
            if step_name in sub["steps"]
        ]
        returncode = next(
            (s["returncode"] for _, s in child_steps if s["returncode"] != 0),
            0,
        )
        latencies = [s["latency_ms"] for _, s in child_steps if s.get("latency_ms") is not None]
        ok_count = sum(1 for _, s in child_steps if s["returncode"] == 0)
        stderr_parts = []
        for name, s in child_steps:
            detail = s.get("stderr") or (s.get("stdout", "") if s["returncode"] != 0 else "")
            if detail:
                stderr_parts.append(f"{name}: {detail}")
        aggregated[step_name] = {
            "argv": [s.get("argv") for _, s in child_steps],
            "returncode": returncode,
            "latency_ms": sum(latencies) if latencies else None,
            "stdout": f"{ok_count}/{len(child_steps)} subpackages ok",
            "stderr": "; ".join(stderr_parts),
        }
    return aggregated


def _exercise_package(
    pkg_dir: Path,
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
        steps[name] = _measure([str(blood), "--db", str(db), *args], pkg_dir)
        return steps[name]["returncode"] == 0

    try:
        fetch_targets = _find_fetch_targets(pkg_dir)
        if fetch_targets:
            # `blood pkg fetch` rejects `--db` because it does not open a store.
            if len(fetch_targets) == 1:
                steps["fetch"] = _measure([str(blood), "pkg", "fetch"], fetch_targets[0])
            else:
                target_results: dict[str, dict[str, Any]] = {}
                for target in fetch_targets:
                    rel = target.relative_to(pkg_dir).as_posix()
                    target_results[rel] = _measure([str(blood), "pkg", "fetch"], target)
                returncode = next(
                    (r["returncode"] for r in target_results.values() if r["returncode"] != 0),
                    0,
                )
                latencies = [
                    r["latency_ms"]
                    for r in target_results.values()
                    if r.get("latency_ms") is not None
                ]
                steps["fetch"] = {
                    "argv": [str(blood), "pkg", "fetch"],
                    "returncode": returncode,
                    "latency_ms": sum(latencies) if latencies else None,
                    "stdout": "\n".join(
                        f"{rel}: {r['stdout']}" for rel, r in target_results.items() if r.get("stdout")
                    ),
                    "stderr": "\n".join(
                        f"{rel}: {r['stderr']}" for rel, r in target_results.items() if r.get("stderr")
                    ),
                    "targets": target_results,
                }
            if steps["fetch"]["returncode"] != 0:
                return steps
        if not run("check", "check"):
            return steps
        if verify and not run("test", "test"):
            return steps
        main = pkg_dir / "main.blood"
        if compile and main.is_file():
            output.mkdir(parents=True, exist_ok=True)
            dest = output / (pkg_dir.name + (".exe" if os.name == "nt" else ""))
            # Never benchmark a stale artifact or publish a partial build.
            with tempfile.TemporaryDirectory(dir=output) as staging:
                binary = Path(staging) / dest.name
                if run("build", "build", "--release", "-o", str(binary)):
                    steps["execute"] = _measure([str(binary), *_startup_args(main)], pkg_dir)
                    st_args = _self_test_args(pkg_dir)
                    if steps["execute"]["returncode"] == 0 and st_args is not None:
                        st = _measure([str(binary), *st_args], pkg_dir)
                        try:
                            parsed = json.loads(st.get("stdout", ""))
                        except (json.JSONDecodeError, TypeError):
                            parsed = None
                        st["ok"] = (
                            st["returncode"] == 0
                            and isinstance(parsed, dict)
                            and parsed.get("ok") is True
                        )
                        if not st["ok"] and st["returncode"] == 0:
                            st["returncode"] = 1
                            st["stderr"] = (
                                f"{st['stderr']}; self-test JSON ok != true"
                                if st.get("stderr")
                                else "self-test JSON ok != true"
                            )
                        steps["self_test"] = st
                    if steps["execute"]["returncode"] == 0 and (
                        "self_test" not in steps or steps["self_test"]["returncode"] == 0
                    ):
                        binary.replace(dest)
                        steps["build"]["artifact"] = str(dest)
    finally:
        if prune_cache:
            run("prune", "cache", "prune")
    return steps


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
    return _exercise_package(
        crate, blood, db, output, verify=verify, compile=compile, prune_cache=prune_cache
    )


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
                children = _discover_child_packages(crate)
                if children:
                    subpackages: dict[str, dict[str, Any]] = {}
                    for child in children:
                        child_db = db / child.name
                        child_steps = _exercise_package(
                            child,
                            blood,
                            child_db,
                            ops / "native_bin" / crate.name,
                            verify=verify,
                            compile=compile,
                            prune_cache=prune_cache,
                        )
                        child_ok = all(s["returncode"] == 0 for s in child_steps.values())
                        subpackages[child.name] = {
                            "db": str(child_db),
                            "status": "ok" if child_ok else "failed",
                            "steps": child_steps,
                        }
                    row["subpackages"] = subpackages
                    steps = row["steps"] = _aggregate_steps(subpackages)
                    row["status"] = (
                        "ok"
                        if all(s["returncode"] == 0 for s in steps.values())
                        and all(sp["status"] == "ok" for sp in subpackages.values())
                        else "failed"
                    )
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
