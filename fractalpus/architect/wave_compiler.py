"""End-to-end 3-Stage Parallel Wave Compiler for Fractalpus Architect.

Pure Python 3.10+ stdlib + internal Fractalpus imports. Compiles a repository
(or explicit target file set) into a provably disjoint, zero-cap parallel wave:
- Stage 1: VoI Scout Allocator (marginal-VoI bounded scouting & risk map)
- Stage 2: Contention Radar + AST Conflict Cones -> Stage-0 Strangler-Fig
  Pre-Split lanes emitted FIRST for every hot contention lock
- Stage 3: AST-Disjoint Micro-Lane Shatter (ZERO invented caps) + Speciated
  Squad Auto-Binding + Dual Emitters (``board_apply_plan`` + ``bus_launch_manifest``)
  + atomic Markdown lane briefs + ``.ops/capability_ledger.jsonl`` receipts.
"""

from __future__ import annotations

from collections import Counter, defaultdict, deque
from dataclasses import dataclass
import json
import os
from pathlib import Path
import posixpath
import re
import shlex
import subprocess
import tempfile
import time
import uuid
from typing import Any, Mapping, Sequence

from fractalpus.architect._source_paths import _path_within_root
from fractalpus.architect.contention_radar import (
    EXT_TO_LANG,
    SKIP_DIRS,
    TEST_DIRS,
    _is_test_file,
    scan_contention,
)
from fractalpus.architect.wave_partitioner import (
    _UnionFind,
    _compile_disjoint_globs,
    _load_specialization_context,
    _make_slug,
    _normalize_rel_path,
    _recommend_specialist,
    _verify_all_lanes_disjoint,
)

SCHEMA_VERSION = "1.0"
WAVE_COMPILER_VERSION = "1.0"
BUS_MANIFEST_SCHEMA_VERSION = "1.0"
NATIVE_ARCHITECT_TIMEOUT_S = 2.0


@dataclass(frozen=True)
class ExecutionDAG:
    """Blood-first parallel execution DAG with disjoint cones, risk, and dependencies."""

    schema_version: str
    engine: str
    used_native: bool
    elapsed_ms: float
    disjoint_verified: bool
    overlap_count: int
    lanes: tuple[dict[str, Any], ...]
    dependencies: dict[str, list[str]]
    contention_risk: dict[str, Any]
    fallback_reason: str | None = None
    binary_sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "engine": self.engine,
            "used_native": self.used_native,
            "elapsed_ms": round(float(self.elapsed_ms), 3),
            "disjoint_verified": self.disjoint_verified,
            "overlap_count": int(self.overlap_count),
            "lane_count": len(self.lanes),
            "lanes": [dict(lane) for lane in self.lanes],
            "dependencies": {k: list(v) for k, v in self.dependencies.items()},
            "contention_risk": dict(self.contention_risk),
            "fallback_reason": self.fallback_reason,
            "binary_sha256": self.binary_sha256,
        }


def _norm_native_path(root: Path, raw: str) -> str:
    norm = _normalize_rel_path(str(raw or ""), root=root)
    return norm or str(raw or "").replace("\\", "/").lstrip("./")


def _try_native_architect_compile(
    root: Path,
    *,
    files: Sequence[str],
    include_tests: bool,
    hot_lock_loc_threshold: int,
    hot_lock_fan_in_churn_threshold: int,
    target_files: Sequence[str] | None,
    timeout_s: float = NATIVE_ARCHITECT_TIMEOUT_S,
    emit_ledger: bool = False,
) -> dict[str, Any]:
    """Run verified ``fractalpus-native architect`` scan (+ wave-compile) with circuit-breaker & parity gate."""
    from contextlib import nullcontext

    from fractalpus.native_cutover.circuit_breaker import (
        CircuitState,
        suppress_native_cutover_ledger,
    )
    from fractalpus.native_cutover.dispatcher import (
        NativeHotPathDispatcher,
        emit_native_dispatch_ledger,
    )
    from fractalpus.native_cutover.manifest import UNIFIED_BINARY_TARGET
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

    with (nullcontext() if emit_ledger else suppress_native_cutover_ledger()):
        return _try_native_architect_compile_impl(
            root,
            files=files,
            include_tests=include_tests,
            hot_lock_loc_threshold=hot_lock_loc_threshold,
            hot_lock_fan_in_churn_threshold=hot_lock_fan_in_churn_threshold,
            target_files=target_files,
            timeout_s=timeout_s,
            emit_ledger=emit_ledger,
            CircuitState=CircuitState,
            NativeHotPathDispatcher=NativeHotPathDispatcher,
            emit_native_dispatch_ledger=emit_native_dispatch_ledger,
            UNIFIED_BINARY_TARGET=UNIFIED_BINARY_TARGET,
            windows_silent_subprocess_kwargs=windows_silent_subprocess_kwargs,
        )


def _try_native_architect_compile_impl(
    root: Path,
    *,
    files: Sequence[str],
    include_tests: bool,
    hot_lock_loc_threshold: int,
    hot_lock_fan_in_churn_threshold: int,
    target_files: Sequence[str] | None,
    timeout_s: float,
    emit_ledger: bool,
    CircuitState: Any,
    NativeHotPathDispatcher: Any,
    emit_native_dispatch_ledger: Any,
    UNIFIED_BINARY_TARGET: str,
    windows_silent_subprocess_kwargs: Any,
) -> dict[str, Any]:

    t0 = time.perf_counter()
    dispatcher = NativeHotPathDispatcher(root, timeout_s=timeout_s)
    ledger_path = root / ".ops" / "capability_ledger.jsonl"

    def _fail(
        reason: str,
        *,
        sha: str = "",
        trip: bool = False,
        record_failure: bool = False,
    ) -> dict[str, Any]:
        elapsed = (time.perf_counter() - t0) * 1000.0
        if trip:
            dispatcher.breaker.trip_open("architect", reason)
        elif record_failure:
            dispatcher.breaker.record_failure("architect", reason)
        if emit_ledger:
            try:
                emit_native_dispatch_ledger(
                    ledger_path,
                    domain="architect",
                    phase="wave_compiler",
                    used_native=False,
                    elapsed_ms=elapsed,
                    binary_sha256=sha,
                    fallback_reason=reason,
                )
            except Exception:  # noqa: BLE001
                pass
        return {
            "used_native": False,
            "engine": "python_fallback",
            "parity_ok": False,
            "elapsed_ms": round(elapsed, 3),
            "fallback_reason": reason,
            "binary_sha256": sha or None,
            "scan_report": None,
            "wave_report": None,
        }

    if dispatcher.is_env_opted_out():
        return _fail("env_opt_out")
    if not dispatcher.breaker.allow_native("architect"):
        st = dispatcher.breaker.get_state("architect")
        return _fail(f"circuit_breaker_{st.state.value.lower()}")
    probe_acquired = dispatcher.breaker.get_state("architect").state == CircuitState.HALF_OPEN

    exe, vr, _src = dispatcher.resolve_verified_unified_binary()
    if exe is None or not vr.verified:
        return _fail(
            f"tampered:{vr.reason}" if vr.tampered else f"binary_unavailable:{vr.reason}",
            sha=vr.actual_sha256 or "",
            trip=vr.tampered,
            record_failure=probe_acquired,
        )
    sha = (vr.actual_sha256 or "").strip().lower()
    verdict_ok, verdict_reason, verdict_trip, _ = dispatcher._validate_verdict_report(
        domain="architect",
        resolved_target=UNIFIED_BINARY_TARGET,
        actual_sha256=sha,
    )
    if not verdict_ok:
        return _fail(
            verdict_reason,
            sha=sha,
            trip=verdict_trip,
            record_failure=probe_acquired,
        )

    def _run_json(sub_argv: list[str]) -> tuple[dict[str, Any] | None, str]:
        argv = dispatcher._build_argv_for_domain(exe, "architect", sub_argv)
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                timeout=timeout_s,
                check=False,
                cwd=str(root),
                **windows_silent_subprocess_kwargs(),
            )
        except subprocess.TimeoutExpired:
            return None, "native_timeout"
        except OSError as exc:
            return None, f"native_os_error:{exc}"
        if proc.returncode != 0:
            return None, f"native_exit_{proc.returncode}"
        try:
            parsed = json.loads(proc.stdout.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            return None, f"native_invalid_json:{exc}"
        if not isinstance(parsed, dict):
            return None, "native_non_object_json"
        if parsed.get("ok") is False or parsed.get("error"):
            return None, f"native_error_payload:{parsed.get('error') or 'ok_false'}"
        return parsed, ""

    scan_args = ["scan", str(root), "--json", "--top", str(max(20, len(files)))]
    if include_tests:
        scan_args.append("--include-tests")
    scan_data, scan_err = _run_json(scan_args)
    if scan_data is None:
        return _fail(scan_err, sha=sha, record_failure=True)
    if not isinstance(scan_data.get("top_locks"), list) or not isinstance(scan_data.get("files_scanned"), int):
        return _fail("native_scan_parity_schema_mismatch", sha=sha, record_failure=True)

    # Normalize paths inside scan_data
    norm_locks: list[dict[str, Any]] = []
    for raw_lock in scan_data.get("top_locks") or ():
        if not isinstance(raw_lock, Mapping):
            continue
        lk = dict(raw_lock)
        lk["path"] = _norm_native_path(root, str(lk.get("path") or ""))
        norm_locks.append(lk)
    scan_norm = dict(scan_data)
    scan_norm["top_locks"] = norm_locks

    wave_norm: dict[str, Any] | None = None
    if target_files is None and not include_tests:
        wc_args = [
            "wave-compile",
            str(root),
            "--json",
            "--lock-loc",
            str(hot_lock_loc_threshold),
            "--lock-fan-in",
            str(max(1, hot_lock_fan_in_churn_threshold)),
        ]
        wc_data, wc_err = _run_json(wc_args)
        if wc_data is None:
            return _fail(wc_err, sha=sha, record_failure=True)
        if (
            wc_data.get("disjoint_verified") is not True
            or not isinstance(wc_data.get("lanes"), list)
            or not isinstance(wc_data.get("stage0_strangler_splits"), list)
        ):
            return _fail("native_wave_parity_schema_mismatch", sha=sha, record_failure=True)

        # Verify disjointness and file coverage parity against discovered files
        named_globs: list[tuple[str, list[str]]] = []
        covered: set[str] = set()
        norm_s0: list[dict[str, Any]] = []
        for idx, sp in enumerate(wc_data.get("stage0_strangler_splits") or (), start=1):
            if not isinstance(sp, Mapping):
                return _fail("native_wave_parity_bad_split", sha=sha, record_failure=True)
            np = _norm_native_path(root, str(sp.get("target_path") or ""))
            if not np:
                return _fail("native_wave_parity_empty_split_path", sha=sha, record_failure=True)
            entry = dict(sp)
            entry["target_path"] = np
            norm_s0.append(entry)
            named_globs.append((f"stage0-{idx:02d}", [np]))
            covered.add(np)
        norm_lanes: list[dict[str, Any]] = []
        for ln in wc_data.get("lanes") or ():
            if not isinstance(ln, Mapping):
                return _fail("native_wave_parity_bad_lane", sha=sha, record_failure=True)
            lid = str(ln.get("lane_id") or "").strip()
            lfiles = [_norm_native_path(root, str(f)) for f in (ln.get("files") or ()) if str(f).strip()]
            lglobs = [_norm_native_path(root, str(g)) for g in (ln.get("owned_globs") or lfiles) if str(g).strip()]
            if not lid or not lfiles or not lglobs:
                return _fail("native_wave_parity_incomplete_lane", sha=sha, record_failure=True)
            entry = dict(ln)
            entry["files"] = lfiles
            entry["owned_globs"] = lglobs
            norm_lanes.append(entry)
            named_globs.append((lid, lglobs))
            covered.update(lfiles)
        try:
            _verify_all_lanes_disjoint(named_globs)
        except ValueError as exc:
            return _fail(f"native_wave_parity_overlap:{exc}", sha=sha, record_failure=True)
        expected = set(files)
        if expected and covered != expected:
            return _fail("native_wave_parity_coverage_mismatch", sha=sha, record_failure=True)
        wave_norm = dict(wc_data)
        wave_norm["stage0_strangler_splits"] = norm_s0
        wave_norm["lanes"] = norm_lanes

    elapsed = (time.perf_counter() - t0) * 1000.0
    dispatcher.breaker.record_success("architect")
    if emit_ledger:
        try:
            emit_native_dispatch_ledger(
                ledger_path,
                domain="architect",
                phase="wave_compiler",
                used_native=True,
                elapsed_ms=elapsed,
                binary_sha256=sha,
                extra_details={"files_scanned": scan_norm["files_scanned"]},
            )
        except Exception:  # noqa: BLE001
            pass
    return {
        "used_native": True,
        "engine": "native_blood",
        "parity_ok": True,
        "elapsed_ms": round(elapsed, 3),
        "fallback_reason": None,
        "binary_sha256": sha or None,
        "scan_report": scan_norm,
        "wave_report": wave_norm,
    }


def _build_execution_dag_from_report(
    all_lanes: Sequence[Mapping[str, Any]],
    *,
    disjoint_verified: bool,
    overlap_count: int,
    stage2_cone_audit: Mapping[str, Any],
    stage2_contention: Mapping[str, Any],
    native_meta: Mapping[str, Any],
) -> ExecutionDAG:
    dag_lanes: list[dict[str, Any]] = []
    deps: dict[str, list[str]] = {}
    for lane in all_lanes:
        slot = str(lane.get("slot") or "")
        lane_deps = [str(d) for d in (lane.get("depends_on") or ())]
        deps[slot] = lane_deps
        dag_lanes.append(
            {
                "slot": slot,
                "cone_id": slot,
                "stage": int(lane.get("stage", 3)),
                "owned_globs": list(lane.get("owned_globs") or ()),
                "files": list(lane.get("files") or ()),
                "depends_on": lane_deps,
            }
        )
    unserialized = list(stage2_cone_audit.get("unserialized_barrel_edges") or ())
    if unserialized:
        dag_lanes = []
        deps = {}
        disjoint_verified = False
    contention_risk = {
        "overall_risk_band": str(stage2_cone_audit.get("overall_risk_band") or "low"),
        "max_risk_score": stage2_cone_audit.get("max_risk_score", 0.0),
        "high_risk_pairs": list(stage2_cone_audit.get("high_risk_pairs") or ()),
        "hot_lock_paths": list(stage2_contention.get("hot_lock_paths") or ()),
        "swarm_parallelism_score": stage2_contention.get("swarm_parallelism_score"),
        "amdahl_serial_fraction_est": stage2_contention.get("amdahl_serial_fraction_est"),
    }
    if unserialized:
        contention_risk["unserialized_barrel_edges"] = unserialized
    return ExecutionDAG(
        schema_version=SCHEMA_VERSION,
        engine=str(native_meta.get("engine") or "python_fallback"),
        used_native=bool(native_meta.get("used_native", False)),
        elapsed_ms=float(native_meta.get("elapsed_ms") or 0.0),
        disjoint_verified=bool(disjoint_verified),
        overlap_count=int(overlap_count),
        lanes=tuple(dag_lanes),
        dependencies=deps,
        contention_risk=contention_risk,
        fallback_reason=native_meta.get("fallback_reason"),
        binary_sha256=native_meta.get("binary_sha256"),
    )


def build_execution_dag(
    repo_root: str | Path,
    *,
    target_files: Sequence[str] | None = None,
    include_tests: bool = False,
    hot_lock_loc_threshold: int = 1500,
    hot_lock_fan_in_churn_threshold: int = 12,
    timeout_s: float = NATIVE_ARCHITECT_TIMEOUT_S,
    prefer_native: bool = True,
    emit_ledger: bool = False,
) -> ExecutionDAG:
    """Build a Blood-first ``ExecutionDAG`` preferring verified ``fractalpus-native architect`` (<15ms)."""
    root = Path(repo_root).resolve()
    files, _ = _discover_polyglot_files(root, target_files, include_tests=include_tests)
    if prefer_native and files and target_files is None and not include_tests:
        native_meta = _try_native_architect_compile(
            root,
            files=files,
            include_tests=include_tests,
            hot_lock_loc_threshold=hot_lock_loc_threshold,
            hot_lock_fan_in_churn_threshold=hot_lock_fan_in_churn_threshold,
            target_files=target_files,
            timeout_s=timeout_s,
            emit_ledger=emit_ledger,
        )
        wave_norm = native_meta.get("wave_report")
        scan_norm = native_meta.get("scan_report")
        if native_meta.get("used_native") and isinstance(wave_norm, Mapping) and isinstance(scan_norm, Mapping):
            lock_by_path = {
                str(lk.get("path") or ""): lk
                for lk in (scan_norm.get("top_locks") or ())
                if isinstance(lk, Mapping)
            }
            dag_lanes: list[dict[str, Any]] = []
            deps: dict[str, list[str]] = {}
            s0_slots: dict[str, str] = {}
            hot_paths: list[str] = []
            for idx, sp in enumerate(wave_norm.get("stage0_strangler_splits") or (), start=1):
                tp = str(sp["target_path"])
                slot = f"stage0-{idx:02d}-{_make_slug(posixpath.splitext(posixpath.basename(tp))[0] or tp)}"
                s0_slots[tp] = slot
                hot_paths.append(tp)
                deps[slot] = []
                dag_lanes.append(
                    {
                        "slot": slot,
                        "cone_id": slot,
                        "stage": 0,
                        "owned_globs": [tp],
                        "files": [tp],
                        "depends_on": [],
                    }
                )
            for ln in wave_norm.get("lanes") or ():
                slot = str(ln["lane_id"])
                lfiles = list(ln["files"])
                lane_deps = sorted(
                    {
                        s0_slots[edge]
                        for f in lfiles
                        for edge in (lock_by_path.get(f, {}).get("coupling_edges") or ())
                        if edge in s0_slots
                    }
                )
                deps[slot] = lane_deps
                dag_lanes.append(
                    {
                        "slot": slot,
                        "cone_id": slot,
                        "stage": 3,
                        "owned_globs": list(ln["owned_globs"]),
                        "files": lfiles,
                        "depends_on": lane_deps,
                    }
                )
            p_score = scan_norm.get("swarm_parallelism_score")
            p_band = str(scan_norm.get("parallelism_band") or "low")
            return ExecutionDAG(
                schema_version=SCHEMA_VERSION,
                engine="native_blood",
                used_native=True,
                elapsed_ms=float(native_meta["elapsed_ms"]),
                disjoint_verified=True,
                overlap_count=0,
                lanes=tuple(dag_lanes),
                dependencies=deps,
                contention_risk={
                    "overall_risk_band": p_band,
                    "max_risk_score": round(max((float(lk.get("contention_score") or 0.0) for lk in lock_by_path.values()), default=0.0), 2),
                    "high_risk_pairs": [],
                    "hot_lock_paths": hot_paths,
                    "swarm_parallelism_score": p_score,
                    "amdahl_serial_fraction_est": scan_norm.get("amdahl_serial_fraction_est"),
                },
                fallback_reason=None,
                binary_sha256=native_meta.get("binary_sha256"),
            )

    report = compile_parallel_wave(
        root,
        target_files=target_files,
        include_tests=include_tests,
        hot_lock_loc_threshold=hot_lock_loc_threshold,
        hot_lock_fan_in_churn_threshold=hot_lock_fan_in_churn_threshold,
        dry_run=True,
        emit_ledger=emit_ledger,
        prefer_native=prefer_native,
    )
    dag_raw = report.get("execution_dag")
    if isinstance(dag_raw, Mapping):
        cone_audit = (
            report.get("stage2_cone_audit")
            if isinstance(report.get("stage2_cone_audit"), Mapping)
            else {}
        )
        unserialized = list(cone_audit.get("unserialized_barrel_edges") or ())
        contention_risk = dict(dag_raw.get("contention_risk") or {})
        if unserialized:
            contention_risk["unserialized_barrel_edges"] = unserialized
            return ExecutionDAG(
                schema_version=str(dag_raw.get("schema_version") or SCHEMA_VERSION),
                engine=str(dag_raw.get("engine") or "python_fallback"),
                used_native=bool(dag_raw.get("used_native", False)),
                elapsed_ms=float(dag_raw.get("elapsed_ms") or 0.0),
                disjoint_verified=False,
                overlap_count=int(dag_raw.get("overlap_count") or 0),
                lanes=(),
                dependencies={},
                contention_risk=contention_risk,
                fallback_reason=dag_raw.get("fallback_reason"),
                binary_sha256=dag_raw.get("binary_sha256"),
            )
        return ExecutionDAG(
            schema_version=str(dag_raw.get("schema_version") or SCHEMA_VERSION),
            engine=str(dag_raw.get("engine") or "python_fallback"),
            used_native=bool(dag_raw.get("used_native", False)),
            elapsed_ms=float(dag_raw.get("elapsed_ms") or 0.0),
            disjoint_verified=bool(dag_raw.get("disjoint_verified", False)),
            overlap_count=int(dag_raw.get("overlap_count") or 0),
            lanes=tuple(dict(ln) for ln in (dag_raw.get("lanes") or ())),
            dependencies={str(k): list(v) for k, v in (dag_raw.get("dependencies") or {}).items()},
            contention_risk=contention_risk,
            fallback_reason=dag_raw.get("fallback_reason"),
            binary_sha256=dag_raw.get("binary_sha256"),
        )
    return _build_execution_dag_from_report(
        [*report.get("stage0_strangler_lanes", ()), *report.get("micro_lanes", ())],
        disjoint_verified=bool(report.get("disjoint_verified", False)),
        overlap_count=int(report.get("overlap_count") or 0),
        stage2_cone_audit=report.get("stage2_cone_audit") or {},
        stage2_contention=report.get("stage2_contention") or {},
        native_meta=report.get("native_architect") or {"engine": "python_fallback", "used_native": False},
    )

POLYGLOT_EXT_TO_LANG: dict[str, str] = {
    **EXT_TO_LANG,
    ".gd": "gdscript",
    ".tscn": "godot_scene",
    ".blood": "blood",
}

BARREL_BASENAMES: frozenset[str] = frozenset(
    {
        "__init__.py",
        "mod.rs",
        "index.ts",
        "index.js",
        "index.tsx",
        "index.jsx",
        "package.blood",
        "package.json",
    }
)

_PY_IMPORT_RE = re.compile(
    r"^\s*(?:from\s+([A-Za-z0-9_.]+)\s+import\s+|import\s+([A-Za-z0-9_.,\s]+))"
)
_TS_IMPORT_RE = re.compile(
    r"""(?:import\s+[^'"]*?\s+from\s+['"]([^'"]+)['"]|require\(\s*['"]([^'"]+)['"]\s*\)|import\s+['"]([^'"]+)['"])"""
)
_GD_LOAD_RE = re.compile(r"""(?:preload|load)\(\s*['"](?:res://)?([^'"]+)['"]\s*\)""")
_BLOOD_IMPORT_RE = re.compile(r"""^\s*(?:import|use|mod)\s+['"]?([A-Za-z0-9_./:-]+)['"]?""")
_RS_USE_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:use|mod)\s+([A-Za-z0-9_:]+)")
_GO_IMPORT_RE = re.compile(r'^\s*(?:import\s+)?(?:[A-Za-z_][A-Za-z0-9_]*\s+)?"([^"]+)"')


def _atomic_write_text(path: Path, text: str) -> str:
    """Atomically write UTF-8 text to ``path`` using temp-file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".wave_compile_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp_name, str(path))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path.as_posix()


def _atomic_write_json(path: Path, payload: Any) -> str:
    return _atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=False) + "\n")


def _count_file_lines(abs_path: Path) -> int:
    try:
        text = abs_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return 0
    if not text:
        return 0
    return len(text.splitlines())


def _estimate_file_tokens(abs_path: Path) -> int:
    try:
        size_bytes = abs_path.stat().st_size
    except OSError:
        return 0
    return max(1, size_bytes // 4) if size_bytes > 0 else 0


def _discover_polyglot_files(
    root: Path,
    target_files: Sequence[str] | None,
    *,
    include_tests: bool,
) -> tuple[list[str], dict[str, int]]:
    """Discover polyglot source files and language counts."""
    files: list[str] = []
    lang_counts: Counter[str] = Counter()

    if target_files is not None:
        seen: set[str] = set()
        for raw in target_files:
            norm = _normalize_rel_path(raw, root=root)
            if not norm or norm in seen or not (root / norm).is_file():
                continue
            seen.add(norm)
            files.append(norm)
        files.sort()
        for rel in files:
            ext = posixpath.splitext(rel)[1].lower()
            lang = POLYGLOT_EXT_TO_LANG.get(ext, "other")
            lang_counts[lang] += 1
        return files, dict(sorted(lang_counts.items()))

    if not root.exists():
        return [], {}

    root_str = str(root)
    for dirpath, dirnames, filenames in os.walk(root_str, topdown=True):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in SKIP_DIRS
            and (include_tests or d not in TEST_DIRS)
            and _path_within_root(root, Path(dirpath) / d)
        )
        for fname in sorted(filenames):
            if not include_tests and _is_test_file(fname):
                continue
            ext = os.path.splitext(fname)[1].lower()
            lang = POLYGLOT_EXT_TO_LANG.get(ext)
            if not lang:
                continue
            abs_p = Path(dirpath) / fname
            if not abs_p.is_file():
                continue
            rel = os.path.relpath(str(abs_p), root_str).replace("\\", "/")
            norm = _normalize_rel_path(rel, root=root)
            if norm:
                files.append(norm)
                lang_counts[lang] += 1

    files.sort()
    return files, dict(sorted(lang_counts.items()))


def _run_stage1_voi(
    root: Path,
    files: Sequence[str],
    *,
    epic_description: str = "",
    parent_cid: str,
    epic_issue: int | str | None,
    budget_tokens: int | None,
    use_jev: bool,
) -> dict[str, Any]:
    """Run Stage-1 VoI scouting with graceful fallback and normalized schema."""
    file_tokens = {rel: _estimate_file_tokens(root / rel) for rel in files}
    total_repo_tokens = sum(file_tokens.values())

    if not files:
        return {
            "selected_count": 0,
            "skipped_count": 0,
            "total_repo_tokens": 0,
            "selected_tokens": 0,
            "token_reduction_pct": 0.0,
            "halted_by_marginal_voi": False,
            "stopping_receipt": {"reason": "empty_repo", "halted": False},
            "scout_manifest": {
                "conversations": [],
                "allocator_summary": {"selected_count": 0, "skipped_count": 0},
                "parallelism_mode": "unlimited",
            },
            "priority_risk_map": {},
        }

    # Path A: dedicated run_stage1_voi_scouting if present
    try:
        import fractalpus.voi_planner as voi_mod

        stage1_fn = getattr(voi_mod, "run_stage1_voi_scouting", None)
        if callable(stage1_fn):
            raw = stage1_fn(
                root,
                target_files=list(files),
                epic_description=epic_description,
                budget_tokens=budget_tokens,
                use_jev=use_jev,
                parent_cid=parent_cid,
                epic_issue=epic_issue,
            )
            if isinstance(raw, Mapping):
                selected_count = int(raw.get("selected_count") or 0)
                skipped_count = int(raw.get("skipped_count") or max(0, len(files) - selected_count))
                tot_tok = int(raw.get("total_repo_tokens") or total_repo_tokens)
                sel_tok = int(raw.get("selected_tokens") or 0)
                reduction = (
                    float(raw["token_reduction_pct"])
                    if "token_reduction_pct" in raw
                    else (
                        round(max(0.0, (1.0 - (sel_tok / tot_tok)) * 100.0), 2)
                        if tot_tok > 0
                        else 0.0
                    )
                )
                return {
                    "selected_count": selected_count,
                    "skipped_count": skipped_count,
                    "total_repo_tokens": tot_tok,
                    "selected_tokens": sel_tok,
                    "token_reduction_pct": reduction,
                    "halted_by_marginal_voi": bool(raw.get("halted_by_marginal_voi", False)),
                    "stopping_receipt": dict(raw.get("stopping_receipt") or {}),
                    "scout_manifest": dict(raw.get("scout_manifest") or {}),
                    "priority_risk_map": dict(raw.get("priority_risk_map") or {}),
                }
    except Exception:  # noqa: BLE001
        pass

    # Path B: compile_voi_scout_manifest + scan_repo_targets
    try:
        from fractalpus.voi_planner import compile_voi_scout_manifest, scan_repo_targets

        targets = scan_repo_targets(root, paths=list(files))
        target_tokens_total = sum(int(getattr(t, "estimated_tokens", 0) or 0) for t in targets)
        if target_tokens_total > 0:
            total_repo_tokens = target_tokens_total

        manifest = compile_voi_scout_manifest(
            root,
            paths=list(files),
            parent_cid=parent_cid,
            epic_issue=_normalize_epic_issue_int(epic_issue),
            budget_tokens=budget_tokens,
            use_jev=use_jev,
        )
        summary = manifest.get("allocator_summary") if isinstance(manifest, Mapping) else {}
        if not isinstance(summary, Mapping):
            summary = {}
        convs = manifest.get("conversations") if isinstance(manifest, Mapping) else []
        if not isinstance(convs, list):
            convs = []

        selected_count = int(summary.get("selected_count", len(convs)))
        skipped_count = int(summary.get("skipped_count", max(0, len(files) - selected_count)))
        selected_tokens = sum(int(c.get("estimated_tokens") or 0) for c in convs if isinstance(c, Mapping))
        if selected_tokens == 0 and summary.get("total_tokens_selected"):
            selected_tokens = int(summary["total_tokens_selected"])
        reduction_pct = (
            round(max(0.0, (1.0 - (selected_tokens / total_repo_tokens)) * 100.0), 2)
            if total_repo_tokens > 0
            else 0.0
        )
        stopping = summary.get("stopping_receipt")
        if not isinstance(stopping, Mapping):
            stopping = {
                "reason": str(summary.get("stop_reason") or "completed"),
                "halted": bool(summary.get("halted_by_marginal_voi", skipped_count > 0)),
            }
        halted = bool(
            summary.get("halted_by_marginal_voi")
            or stopping.get("halted")
            or skipped_count > 0
        )

        priority_risk_map: dict[str, float] = {}
        for c in convs:
            if not isinstance(c, Mapping):
                continue
            tid = _normalize_rel_path(str(c.get("target_id") or ""))
            if tid:
                priority_risk_map[tid] = round(float(c.get("net_voi") or 0.0), 6)

        return {
            "selected_count": selected_count,
            "skipped_count": skipped_count,
            "total_repo_tokens": total_repo_tokens,
            "selected_tokens": selected_tokens,
            "token_reduction_pct": reduction_pct,
            "halted_by_marginal_voi": halted,
            "stopping_receipt": dict(stopping),
            "scout_manifest": dict(manifest) if isinstance(manifest, Mapping) else {},
            "priority_risk_map": priority_risk_map,
        }
    except Exception:  # noqa: BLE001
        pass

    # Path C: pure-Python token-estimate fallback
    selected: list[str] = []
    selected_tokens = 0
    for rel in sorted(files, key=lambda p: (-file_tokens.get(p, 0), p)):
        tok = file_tokens.get(rel, 0)
        if budget_tokens is not None and selected and (selected_tokens + tok) > budget_tokens:
            continue
        selected.append(rel)
        selected_tokens += tok
    skipped_count = max(0, len(files) - len(selected))
    reduction_pct = (
        round(max(0.0, (1.0 - (selected_tokens / total_repo_tokens)) * 100.0), 2)
        if total_repo_tokens > 0
        else 0.0
    )
    priority_risk_map = {
        rel: round(file_tokens.get(rel, 0) / max(1, total_repo_tokens), 6)
        for rel in selected
    }
    return {
        "selected_count": len(selected),
        "skipped_count": skipped_count,
        "total_repo_tokens": total_repo_tokens,
        "selected_tokens": selected_tokens,
        "token_reduction_pct": reduction_pct,
        "halted_by_marginal_voi": skipped_count > 0,
        "stopping_receipt": {
            "reason": "budget_tokens" if skipped_count > 0 else "all_selected",
            "halted": skipped_count > 0,
            "fallback": True,
        },
        "scout_manifest": {
            "conversations": [
                {
                    "slot": f"voi-scout-{i}",
                    "title": f"VoI Scout: {rel}",
                    "level": "L3",
                    "role": "researcher",
                    "read_only": True,
                    "owned_globs": [rel],
                    "target_id": rel,
                    "estimated_tokens": file_tokens.get(rel, 0),
                }
                for i, rel in enumerate(selected, start=1)
            ],
            "allocator_summary": {
                "selected_count": len(selected),
                "skipped_count": skipped_count,
            },
            "parallelism_mode": "unlimited",
        },
        "priority_risk_map": priority_risk_map,
    }


def _extract_regex_import_edges(
    root: Path,
    files: Sequence[str],
) -> set[tuple[str, str]]:
    """Lightweight regex fallback to catch directed (importer -> imported) edges across polyglot files."""
    file_set = set(files)
    by_stem: dict[str, list[str]] = defaultdict(list)
    by_module: dict[str, str] = {}
    for rel in files:
        stem = posixpath.splitext(posixpath.basename(rel))[0]
        by_stem[stem].append(rel)
        no_ext = posixpath.splitext(rel)[0]
        by_module[no_ext.replace("/", ".")] = rel
        if rel.endswith("/__init__.py"):
            pkg = posixpath.dirname(rel).replace("/", ".")
            by_module[pkg] = rel

    directed: set[tuple[str, str]] = set()
    for src in files:
        abs_p = root / src
        try:
            text = abs_p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        ext = posixpath.splitext(src)[1].lower()
        src_dir = posixpath.dirname(src)
        candidates: list[str] = []

        if ext == ".py":
            for line in text.splitlines():
                m = _PY_IMPORT_RE.match(line)
                if not m:
                    continue
                if m.group(1):
                    candidates.append(m.group(1).lstrip("."))
                elif m.group(2):
                    for part in m.group(2).split(","):
                        tok = part.strip().split(" as ")[0].strip()
                        if tok:
                            candidates.append(tok)
        elif ext in (".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs"):
            for m in _TS_IMPORT_RE.finditer(text):
                spec = m.group(1) or m.group(2) or m.group(3) or ""
                if spec:
                    candidates.append(spec)
        elif ext in (".gd", ".tscn"):
            for m in _GD_LOAD_RE.finditer(text):
                candidates.append(m.group(1))
        elif ext == ".blood":
            for line in text.splitlines():
                m = _BLOOD_IMPORT_RE.match(line)
                if m:
                    candidates.append(m.group(1))
        elif ext == ".rs":
            for line in text.splitlines():
                m = _RS_USE_RE.match(line)
                if m:
                    candidates.append(m.group(1).replace("::", "/"))
        elif ext == ".go":
            for line in text.splitlines():
                m = _GO_IMPORT_RE.match(line)
                if m:
                    candidates.append(m.group(1))

        for raw_spec in candidates:
            spec = raw_spec.strip()
            if not spec:
                continue
            # Direct repo-relative match
            norm_direct = _normalize_rel_path(spec)
            if norm_direct in file_set and norm_direct != src:
                directed.add((src, norm_direct))
                continue
            # Relative path resolution (e.g. ./foo, ../bar)
            if spec.startswith("."):
                joined = _normalize_rel_path(posixpath.join(src_dir, spec))
                if joined in file_set and joined != src:
                    directed.add((src, joined))
                    continue
                for try_ext in POLYGLOT_EXT_TO_LANG:
                    if (joined + try_ext) in file_set and (joined + try_ext) != src:
                        directed.add((src, joined + try_ext))
                        break
                continue
            # Dotted module match
            if spec in by_module and by_module[spec] != src:
                directed.add((src, by_module[spec]))
                continue
            # Unique stem fallback for local imports (e.g. `use crate::foo` or `import foo`)
            tail = spec.replace("::", "/").replace(".", "/").rstrip("/").split("/")[-1]
            matches = [p for p in by_stem.get(tail, ()) if p != src]
            if len(matches) == 1:
                directed.add((src, matches[0]))

    return directed


def _detect_hot_lock_reasons(
    *,
    lines: int,
    import_fan_in: int,
    commit_touches: int,
    is_dispatch_hub: bool,
    hot_lock_loc_threshold: int,
    hot_lock_fan_in_churn_threshold: int,
) -> list[str]:
    reasons: list[str] = []
    if lines > hot_lock_loc_threshold:
        reasons.append(f"loc_exceeds_{hot_lock_loc_threshold} ({lines} lines)")
    if import_fan_in >= 2 and (import_fan_in * max(1, commit_touches)) >= hot_lock_fan_in_churn_threshold:
        reasons.append(
            f"fan_in_churn_{import_fan_in}x{max(1, commit_touches)}_ge_{hot_lock_fan_in_churn_threshold}"
        )
    if is_dispatch_hub and lines >= 600:
        reasons.append(f"dispatch_hub_with_{lines}_lines")
    return reasons


def _bind_lane_to_squad(
    *,
    root: Path,
    lane_slot: str,
    lane_title: str,
    lane_files: Sequence[str],
    owned_globs: Sequence[str],
    signals: Sequence[Any],
    repo_stack: Sequence[str],
    archetypes: Sequence[Any],
    infer_fn: Any,
    discover_fn: Any,
    epic_description: str = "",
    is_stage0_strangler: bool = False,
) -> dict[str, Any]:
    """Bind a lane to a speciated squad with zero-warning structured fallback."""
    spec = _recommend_specialist(
        root=root,
        lane_title=lane_title,
        lane_files=lane_files,
        owned_globs=owned_globs,
        signals=signals,
        repo_stack=repo_stack,
        archetypes=archetypes,
        infer_task_family_fn=infer_fn,
        discover_repo_domains_fn=discover_fn,
    )
    task_family = str(spec.get("task_family") or "general")

    # Path A: match_lane_to_speciated_squad if available
    try:
        import fractalpus.squads as squads_mod

        match_fn = getattr(squads_mod, "match_lane_to_speciated_squad", None)
        if callable(match_fn):
            res = match_fn(
                root,
                lane_title=lane_title,
                lane_files=list(lane_files),
                owned_globs=list(owned_globs),
                task_family=task_family,
                repo_stack=list(repo_stack),
                epic_description=epic_description,
                is_stage0_strangler=is_stage0_strangler,
            )
            if isinstance(res, Mapping):
                has_fw_receipt = bool(str(res.get("firewall_receipt_sha256") or "").strip())
                fw_allowed = bool(res.get("firewall_allowed", False))
                res_verified = (
                    bool(res["firewall_verified"])
                    if "firewall_verified" in res
                    else (fw_allowed and has_fw_receipt)
                )
                return {
                    "squad_id": str(res.get("squad_id") or f"squad-{_make_slug(lane_slot)}"),
                    "role": str(res.get("role") or "implementer"),
                    "domain": str(res.get("domain") or "general"),
                    "task_family": str(res.get("task_family") or task_family),
                    "recommended_archetype": str(res.get("recommended_archetype") or ""),
                    "instructions_delta": str(res.get("instructions_delta") or ""),
                    "firewall_verified": res_verified,
                    "warnings": list(res.get("warnings") or []),
                    "source": str(res.get("source") or "match_lane_to_speciated_squad"),
                }
    except Exception:  # noqa: BLE001
        pass

    # Path B: resolve_squad_for_task + _recommend_specialist
    domains = list(spec.get("domains") or [])
    recommended_archetype = str(spec.get("recommended_archetype") or "")
    primary_domain = domains[0] if domains else (task_family if task_family != "general" else "core")

    blueprint = None
    try:
        from fractalpus.squads import resolve_squad_for_task

        blueprint = resolve_squad_for_task(
            root,
            lane_title,
            owned_globs=list(owned_globs),
            repo_stack=list(repo_stack),
            include_shadow=True,
        )
    except Exception:  # noqa: BLE001
        blueprint = None

    if blueprint is not None:
        squad_id = str(getattr(blueprint, "squad_id", "") or f"squad-{_make_slug(primary_domain)}")
        role = str(getattr(blueprint, "role", "") or "implementer")
        domain = str(getattr(blueprint, "domain", "") or primary_domain)
        instructions_delta = str(getattr(blueprint, "instructions_delta", "") or "")
        raw_fw_receipt = str(getattr(blueprint, "firewall_receipt_sha256", "") or "").strip()
        raw_members = getattr(blueprint, "members", ()) or ()
        has_verified_blueprint = bool(
            raw_fw_receipt and (raw_members or instructions_delta.strip())
        )
        return {
            "squad_id": squad_id,
            "role": role,
            "domain": domain,
            "task_family": task_family,
            "recommended_archetype": recommended_archetype or squad_id,
            "instructions_delta": instructions_delta,
            "firewall_verified": has_verified_blueprint,
            "firewall_reason": (
                "blueprint_receipt_verified"
                if has_verified_blueprint
                else "unverified_empty_or_unreceipted_blueprint"
            ),
            "warnings": [],
            "source": "resolve_squad_for_task",
        }

    fallback_id = f"squad-{_make_slug(recommended_archetype or primary_domain or lane_slot)}"
    return {
        "squad_id": fallback_id,
        "role": "implementer",
        "domain": primary_domain,
        "task_family": task_family,
        "recommended_archetype": recommended_archetype or fallback_id,
        "instructions_delta": "",
        "firewall_verified": False,
        "firewall_reason": "empty_synthesized_fallback_squad",
        "warnings": [],
        "source": "specialization_fallback",
    }


def _render_apply_command(argv: list[str]) -> str:
    """Display only. Automation should pass architect_apply_argv without a shell."""
    if os.name != "nt":
        return shlex.join(argv)
    # Double quotes also protect operators in cmd.exe for ordinary Windows paths.
    if not re.search(r'[$`"%!“”„]', argv[-1]):
        return " ".join([*argv[:-1], f'"{argv[-1]}"'])
    # PowerShell literal strings escape embedded quote characters by doubling.
    path = re.sub("[‘’‚‛']", lambda m: m[0] * 2, argv[-1])
    return " ".join([*argv[:-1], f"'{path}'"])


def _render_lane_brief(
    lane: Mapping[str, Any],
    *,
    epic_description: str,
    epic_issue: int | str | None,
) -> str:
    slot = str(lane.get("slot") or "")
    title = str(lane.get("title") or slot)
    stage = int(lane.get("stage", 3))
    globs = list(lane.get("owned_globs") or [])
    files = list(lane.get("files") or [])
    depends_on = list(lane.get("depends_on") or [])
    squad = lane.get("squad_binding") if isinstance(lane.get("squad_binding"), Mapping) else {}

    lines: list[str] = [
        f"# Lane Brief: {slot}",
        "",
        f"- **Title**: {title}",
        f"- **Stage**: Stage-{stage} ({'Strangler-Fig Pre-Split' if stage == 0 else 'AST-Disjoint Micro-Lane'})",
    ]
    if epic_issue is not None:
        lines.append(f"- **Epic Issue**: #{epic_issue}")
    if epic_description:
        lines.append(f"- **Epic**: {epic_description}")
    if depends_on:
        lines.append(f"- **Depends On**: {', '.join(depends_on)}")
    if squad:
        lines.append(
            f"- **Squad**: `{squad.get('squad_id', '')}` (role=`{squad.get('role', 'implementer')}`, "
            f"domain=`{squad.get('domain', 'core')}`)"
        )
    lines.append("")
    lines.append("## Owned Globs (Strictly Disjoint)")
    for g in globs:
        lines.append(f"- `{g}`")
    lines.append("")
    lines.append("## Target Files")
    for f in files:
        lines.append(f"- `{f}`")

    if lane.get("is_stage0_strangler_lane"):
        lines.append("")
        lines.append("## Stage-0 Strangler-Fig Pre-Split")
        shell = "PowerShell" if os.name == "nt" else "POSIX sh"
        lines.append(f"- **Command** ({shell}): `{lane['architect_apply_command']}`")
        reasons = list(lane.get("hot_lock_reasons") or [])
        if reasons:
            lines.append(f"- **Hot-Lock Reasons**: {', '.join(reasons)}")
        cells = list(lane.get("proposed_cells") or [])
        if cells:
            lines.append(f"- **Proposed Cells**: {len(cells)}")

    lines.append("")
    return "\n".join(lines)


def _normalize_epic_issue_int(epic_issue: int | str | None) -> int | None:
    if epic_issue is None or isinstance(epic_issue, bool):
        return None
    if isinstance(epic_issue, int):
        return epic_issue if epic_issue >= 1 else None
    text = str(epic_issue).strip().lstrip("#")
    if text.isdigit():
        val = int(text)
        return val if val >= 1 else None
    return None


def _build_board_apply_plan(
    *,
    epic_description: str,
    epic_issue_int: int | None,
    stage0_lanes: Sequence[Mapping[str, Any]],
    micro_lanes: Sequence[Mapping[str, Any]],
    repo_slug: str = "",
) -> dict[str, Any]:
    all_lanes = [*stage0_lanes, *micro_lanes]
    if not all_lanes:
        return {
            "schema_version": SCHEMA_VERSION,
            "repo": repo_slug,
            "epics": [],
            "standalone_issues": [],
        }

    level = "L2" if len(all_lanes) >= 15 else "L3"
    sub_issues: list[dict[str, Any]] = []
    for lane in all_lanes:
        slot = str(lane["slot"])
        labels = ["type:feature", f"level:{level}", "status:ready"]
        command = {}
        if lane.get("is_stage0_strangler_lane"):
            command = {
                "architect_apply_argv": list(lane["architect_apply_argv"]),
                "architect_apply_command": lane["architect_apply_command"],
            }
        sub_issues.append(
            {
                **command,
                "key": slot,
                "title": str(lane["title"]),
                "body": str(lane.get("brief_markdown") or lane["title"]),
                "status": "ready",
                "labels": labels,
                "owned_globs": list(lane["owned_globs"]),
            }
        )

    epic_entry: dict[str, Any] = {
        "key": "epic_wave",
        "title": epic_description.strip() or "Compiled Parallel Wave",
        "status": "ready",
        "labels": ["type:epic", "level:L0", "status:ready"],
        "sub_issues": sub_issues,
    }
    if epic_issue_int is not None:
        epic_entry["existing_issue"] = epic_issue_int

    return {
        "schema_version": SCHEMA_VERSION,
        "repo": repo_slug,
        "epics": [epic_entry],
        "standalone_issues": [],
    }


def _build_bus_launch_manifest(
    *,
    run_id: str,
    root: Path,
    epic_issue_int: int | None,
    parent_cid: str,
    granularity: str,
    stage0_lanes: Sequence[Mapping[str, Any]],
    micro_lanes: Sequence[Mapping[str, Any]],
    repo_slug: str,
    voi_priority_map: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    priority_map = voi_priority_map or {}
    conversations: list[dict[str, Any]] = []
    for lane in [*stage0_lanes, *micro_lanes]:
        squad = lane.get("squad_binding") if isinstance(lane.get("squad_binding"), Mapping) else {}
        lane_files = list(lane.get("files") or [])
        voi_priority = max(
            (float(priority_map.get(f, 0.0)) for f in lane_files),
            default=0.0,
        )
        is_s0 = bool(lane.get("is_stage0_strangler_lane"))
        conv: dict[str, Any] = {
            "slot": str(lane["slot"]),
            "title": str(lane["title"]),
            "level": "L2",
            "role": str(squad.get("role") or "implementer"),
            "stage": int(lane.get("stage", 3)),
            "is_stage0_strangler_lane": is_s0,
            "depends_on": list(lane.get("depends_on") or []),
            "owned_globs": list(lane["owned_globs"]),
            "files": lane_files,
            "brief_file": lane["brief_path"],
            "output_dir": lane["output_dir"],
            "brief_markdown": str(lane.get("brief_markdown") or ""),
            "speciated_squad": dict(squad),
            "voi_priority": round(voi_priority, 6),
        }
        if is_s0 and lane.get("architect_apply_command"):
            conv["architect_apply_argv"] = list(lane["architect_apply_argv"])
            conv["architect_apply_command"] = str(lane["architect_apply_command"])
        if parent_cid:
            conv["parent_conversation_id"] = parent_cid
        if epic_issue_int is not None:
            conv["epic_issue"] = epic_issue_int
        conversations.append(conv)

    metadata: dict[str, Any] = {
        "parallelism_mode": "unlimited",
        "granularity": granularity,
        "stage0_strangler_slots": [str(ln["slot"]) for ln in stage0_lanes],
        "micro_lane_slots": [str(ln["slot"]) for ln in micro_lanes],
        "wave_compiler_version": WAVE_COMPILER_VERSION,
    }
    if repo_slug:
        metadata["repo_slug"] = repo_slug

    manifest: dict[str, Any] = {
        "schema_version": BUS_MANIFEST_SCHEMA_VERSION,
        "run_id": run_id,
        "auto_role_layer": "L2",
        "parent_conversation_id": parent_cid,
        "repo_root": root.as_posix(),
        "metadata": metadata,
        "tags": ["architect", "wave-compiler", f"granularity:{granularity}"],
        "conversations": conversations,
    }
    if epic_issue_int is not None:
        manifest["epic_issue"] = epic_issue_int
    return manifest


def _emit_architect_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Fail-open DecisionContractV1 + DecisionEffectV1 2-event telemetry emitter."""
    if detail and detail.get("dry_run"):
        return None
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR")
    if env_ops:
        eff_ops: Path | str = env_ops
    elif ops_dir is not None and Path(ops_dir).is_dir():
        eff_ops = ops_dir
    else:
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:  # noqa: BLE001
        return None
    organ_id = "fractalpus.architect.wave_compiler"
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0 if effective else 1,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"architect:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:  # noqa: BLE001
        return None


def _emit_ledger_event(
    receipt: dict[str, Any], state: str, **detail: Any
) -> None:
    """Link credit to a persisted invocation, retaining any recorder failure."""
    try:
        from fractalpus.smartscripts.recorder import emit_capability_ledger_event

        event = emit_capability_ledger_event(
            Path(receipt["ledger_path"]),
            capability_id="architect.wave_compile",
            state=state,
            kind="organ",
            execution_id=receipt["execution_id"],
            parent_event_id=receipt.get("invoked_event_id"),
            provenance="live_execution",
            detail=detail,
        )
        receipt[f"{state}_event_id"] = event["event_id"]
        receipt["recorded"] = True
    except Exception as exc:  # noqa: BLE001
        receipt.update(recorded=False, error=str(exc))


def _write_wave_artifacts(
    report: dict[str, Any],
    output_dir: str | Path | None,
    board_plan_out: str | Path | None,
    bus_manifest_out: str | Path | None,
    *,
    suppress_manifest: bool = False,
) -> None:
    """Finish all requested JSON writes before the compiler can claim credit."""
    written = report["written_artifacts"]
    out = Path(output_dir).resolve() if output_dir is not None else None
    for key, extra in (
        ("board_apply_plan", board_plan_out),
        ("bus_launch_manifest", bus_manifest_out),
    ):
        if key == "bus_launch_manifest" and suppress_manifest:
            continue
        if out is not None:
            written[key] = _atomic_write_json(out / f"{key}.json", report[key])
        if extra is not None:
            written[f"{key}_out"] = _atomic_write_json(Path(extra).absolute(), report[key])
    if out is not None:
        # This snapshot can attest only to invocation. The caller gets the final receipt.
        written["wave_compile_report"] = _atomic_write_json(out / "wave_compile_report.json", report)


def compile_parallel_wave(
    repo_root: str | Path,
    *,
    epic_description: str = "",
    target_files: Sequence[str] | None = None,
    epic_issue: int | str | None = None,
    parent_cid: str = "",
    granularity: str = "micro",
    hot_lock_loc_threshold: int = 1500,
    hot_lock_fan_in_churn_threshold: int = 12,
    budget_tokens: int | None = None,
    output_dir: str | Path | None = None,
    briefs_dir: str | Path | None = None,
    board_plan_out: str | Path | None = None,
    bus_manifest_out: str | Path | None = None,
    dry_run: bool = False,
    include_tests: bool = False,
    max_commits: int = 200,
    use_jev: bool = False,
    emit_ledger: bool = True,
    repo_slug: str = "",
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Compile real repository files. Dry runs preview paths without writing.

    Standalone manifests use a private temporary directory for briefs and worker
    output. It persists for launch. Supply output_dir to control its location.
    """
    if granularity not in ("micro", "cluster"):
        raise ValueError(
            f"Unsupported granularity {granularity!r}; expected 'micro' or 'cluster'"
        )

    root = Path(repo_root).resolve()
    parent_cid_str = str(parent_cid or "")
    epic_issue_int = _normalize_epic_issue_int(epic_issue)

    files, languages = _discover_polyglot_files(
        root,
        target_files,
        include_tests=include_tests,
    )
    file_set = set(files)
    should_emit = bool(emit_ledger and not dry_run)
    run_id = f"wave-compile-{uuid.uuid4().hex[:12]}"
    ledger_receipt: dict[str, Any] = {"recorded": False, "skipped": True}
    if should_emit:
        ledger_receipt = {
            "recorded": False,
            "ledger_path": (root / ".ops" / "capability_ledger.jsonl").as_posix(),
            "execution_id": f"wave_compile_{uuid.uuid4().hex[:12]}",
        }
        _emit_ledger_event(ledger_receipt, "invoked", granularity=granularity, file_count=len(files))

    # Stage 1: VoI Scout Allocator
    stage1_voi = _run_stage1_voi(
        root,
        files,
        epic_description=epic_description,
        parent_cid=parent_cid_str,
        epic_issue=epic_issue,
        budget_tokens=budget_tokens,
        use_jev=use_jev,
    )

    if not files:
        board_apply_plan = _build_board_apply_plan(
            epic_description=epic_description,
            epic_issue_int=epic_issue_int,
            stage0_lanes=[],
            micro_lanes=[],
            repo_slug=repo_slug,
        )
        bus_launch_manifest = _build_bus_launch_manifest(
            run_id=run_id,
            root=root,
            epic_issue_int=epic_issue_int,
            parent_cid=parent_cid_str,
            granularity=granularity,
            stage0_lanes=[],
            micro_lanes=[],
            repo_slug=repo_slug,
            voi_priority_map=stage1_voi.get("priority_risk_map"),
        )
        written_artifacts: dict[str, Any] = {"briefs": []}
        report: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "dry_run": dry_run,
            "repo_root": root.as_posix(),
            "epic_description": epic_description,
            "epic_issue": epic_issue,
            "granularity": granularity,
            "file_count": 0,
            "lane_count": 0,
            "stage0_strangler_count": 0,
            "micro_lane_count": 0,
            "disjoint_verified": True,
            "overlap_count": 0,
            "languages": languages,
            "stage1_voi": stage1_voi,
            "stage2_contention": {
                "hot_lock_count": 0,
                "hot_lock_paths": [],
                "ast_edge_count": 0,
                "comod_edge_count": 0,
            },
            "stage2_cone_audit": {
                "high_risk_pairs": [],
                "cone_count": 0,
                "symbols_indexed": 0,
                "safe_for_parallel_dispatch": True,
                "max_risk_score": 0.0,
                "overall_risk_band": "low",
            },
            "stage0_strangler_lanes": [],
            "micro_lanes": [],
            "squad_binding_summary": {
                "total_bound": 0,
                "warning_count": 0,
                "unique_squads_used": [],
                "catalog_size": 0,
            },
            "board_apply_plan": board_apply_plan,
            "bus_launch_manifest": bus_launch_manifest,
            "written_artifacts": written_artifacts,
            "capability_ledger_receipt": ledger_receipt,
        }
        if not dry_run:
            _write_wave_artifacts(report, output_dir, board_plan_out, bus_manifest_out)
            if should_emit:
                _emit_architect_decision_effect(
                    action="compile_parallel_wave",
                    consumer_id="fractalpus.architect.cli:wave-compile",
                    activation_mechanism="fractalpus.architect.wave_compiler:compile_parallel_wave",
                    before="files=0",
                    after="lanes=0",
                    receipt_id=str(ledger_receipt.get("execution_id") or run_id),
                    effective=False,
                    ops_dir=root / ".ops",
                    detail={"granularity": granularity, "file_count": 0, "lane_count": 0},
                )
        return report

    # Stage 2: Blood-first native scan (with Python fallback circuit-breaker) + AST Conflict Cones
    from fractalpus.architect import ast_conflict_cones
    from fractalpus.architect.strangler_planner import plan_strangler_split

    if prefer_native:
        native_meta = _try_native_architect_compile(
            root,
            files=files,
            include_tests=include_tests,
            hot_lock_loc_threshold=hot_lock_loc_threshold,
            hot_lock_fan_in_churn_threshold=hot_lock_fan_in_churn_threshold,
            target_files=target_files,
            emit_ledger=(emit_ledger and not dry_run),
        )
    else:
        native_meta = {
            "used_native": False,
            "engine": "python_fallback",
            "parity_ok": False,
            "elapsed_ms": 0.0,
            "fallback_reason": "prefer_native_disabled",
            "binary_sha256": None,
            "scan_report": None,
            "wave_report": None,
        }

    native_scan = native_meta.get("scan_report")
    if isinstance(native_scan, Mapping) and (
        bool(native_scan.get("git_available")) or max_commits <= 0 or not (root / ".git").exists()
    ):
        scan_report = dict(native_scan)
    else:
        scan_report = scan_contention(
            root,
            top_n=max(20, len(files)),
            max_commits=max_commits,
            exclude_tests=not include_tests,
            emit_ledger=should_emit,
        )
        if isinstance(native_scan, Mapping):
            scan_report.setdefault("swarm_parallelism_score", native_scan.get("swarm_parallelism_score"))
            scan_report.setdefault("amdahl_serial_fraction_est", native_scan.get("amdahl_serial_fraction_est"))
    symbol_graph = ast_conflict_cones.build_symbol_graph(
        root,
        exclude_tests=not include_tests,
        emit_ledger=should_emit,
    )

    # Count actual lines of every file directly
    actual_lines: dict[str, int] = {rel: _count_file_lines(root / rel) for rel in files}

    # Build directed (importer -> imported) and undirected AST/import edges
    directed_imports: set[tuple[str, str]] = set()
    ast_edges: set[tuple[str, str]] = set()
    graph_files = symbol_graph.get("files") if isinstance(symbol_graph, Mapping) else {}
    if isinstance(graph_files, Mapping):
        for src, info in graph_files.items():
            if src not in file_set or not isinstance(info, Mapping):
                continue
            for imp in info.get("imports") or ():
                if not isinstance(imp, Mapping):
                    continue
                tgt = str(imp.get("target_file") or "")
                if tgt in file_set and tgt != src:
                    directed_imports.add((src, tgt))
                    edge = (src, tgt) if src < tgt else (tgt, src)
                    ast_edges.add(edge)

    reverse_edges = symbol_graph.get("reverse_edges") if isinstance(symbol_graph, Mapping) else {}
    if isinstance(reverse_edges, Mapping):
        for tgt, rev_list in reverse_edges.items():
            if tgt not in file_set or not isinstance(rev_list, list):
                continue
            for rev in rev_list:
                if not isinstance(rev, Mapping):
                    continue
                src = str(rev.get("source_file") or "")
                if src in file_set and src != tgt:
                    directed_imports.add((src, tgt))
                    edge = (src, tgt) if src < tgt else (tgt, src)
                    ast_edges.add(edge)

    # Lightweight polyglot regex import fallback
    regex_directed = _extract_regex_import_edges(root, files)
    for src, tgt in regex_directed:
        directed_imports.add((src, tgt))
        edge = (src, tgt) if src < tgt else (tgt, src)
        ast_edges.add(edge)

    # Compute fan-in from directed imports + contention radar
    import_fan_in_map: Counter[str] = Counter()
    for _src, tgt in directed_imports:
        import_fan_in_map[tgt] += 1

    top_locks = scan_report.get("top_locks") or [] if isinstance(scan_report, Mapping) else []
    lock_by_path: dict[str, Mapping[str, Any]] = {}
    strong_comod_edges: set[tuple[str, str]] = set()
    for lock in top_locks:
        if not isinstance(lock, Mapping):
            continue
        src = _normalize_rel_path(str(lock.get("path") or ""))
        if src not in file_set:
            continue
        lock_by_path[src] = lock
        for partner in lock.get("co_mod_partners") or ():
            if not isinstance(partner, Mapping):
                continue
            tgt = _normalize_rel_path(str(partner.get("path") or ""))
            if tgt not in file_set or tgt == src:
                continue
            shared = int(partner.get("shared_commits") or 0)
            if shared >= 2:
                edge = (src, tgt) if src < tgt else (tgt, src)
                strong_comod_edges.add(edge)

    # Detect EVERY hot contention lock
    hot_locks: list[dict[str, Any]] = []
    hot_lock_paths: set[str] = set()
    for path in files:
        lock = lock_by_path.get(path, {})
        lines = actual_lines.get(path, int(lock.get("lines") or 0))
        fan_in = max(int(lock.get("import_fan_in") or 0), import_fan_in_map.get(path, 0))
        commit_touches = int(lock.get("commit_touches") or lock.get("commits") or 1)
        is_dispatch_hub = bool(lock.get("is_dispatch_hub", False))
        reasons = _detect_hot_lock_reasons(
            lines=lines,
            import_fan_in=fan_in,
            commit_touches=commit_touches,
            is_dispatch_hub=is_dispatch_hub,
            hot_lock_loc_threshold=hot_lock_loc_threshold,
            hot_lock_fan_in_churn_threshold=hot_lock_fan_in_churn_threshold,
        )
        if not reasons:
            continue
        hot_lock_paths.add(path)
        plan_obj: dict[str, Any] | None = None
        proposed_cells: list[dict[str, Any]] = []
        try:
            plan_obj = plan_strangler_split(path, repo_path=root, emit_ledger=False)
            raw_cells = plan_obj.get("cells") if isinstance(plan_obj, Mapping) else None
            if isinstance(raw_cells, list):
                proposed_cells = raw_cells
        except Exception:  # noqa: BLE001
            plan_obj = None
            proposed_cells = []

        hot_locks.append(
            {
                "path": path,
                "lines": lines,
                "import_fan_in": fan_in,
                "commit_touches": commit_touches,
                "is_dispatch_hub": is_dispatch_hub,
                "contention_score": float(lock.get("contention_score") or 0.0),
                "hot_lock_reasons": reasons,
                "proposed_cells": proposed_cells,
                "strangler_plan": plan_obj,
            }
        )

    hot_locks.sort(key=lambda item: (-item["contention_score"], -item["lines"], item["path"]))

    # Stage 3: AST-Disjoint Micro-Lane Shatter (ZERO invented caps)
    non_hot_files = [f for f in files if f not in hot_lock_paths]
    non_hot_set = set(non_hot_files)

    if granularity == "micro":
        uf = _UnionFind(non_hot_files)

        def _is_barrel(path: str) -> bool:
            return posixpath.basename(path).lower() in BARREL_BASENAMES

        # First pass: build non-barrel union-find clusters without collapsing
        # independent leaves through a shared barrel (e.g. __init__.py).
        barrel_same_pkg_members: dict[str, list[str]] = defaultdict(list)
        for a, b in sorted(ast_edges | strong_comod_edges):
            if a not in non_hot_set or b not in non_hot_set:
                continue
            a_barrel = _is_barrel(a)
            b_barrel = _is_barrel(b)
            if a_barrel or b_barrel:
                pkg_dir = posixpath.dirname(a)
                if pkg_dir not in ("", ".") and pkg_dir == posixpath.dirname(b):
                    if a_barrel and not b_barrel:
                        barrel_same_pkg_members[a].append(b)
                    elif b_barrel and not a_barrel:
                        barrel_same_pkg_members[b].append(a)
                continue
            uf.union(a, b)

        # Second pass: fold a barrel into a same-package non-barrel cluster ONLY
        # when it touches exactly 1 distinct cluster root. Hub barrels touching
        # >= 2 distinct independent clusters stay in their own lane and are
        # serialized via acyclic cross-lane depends_on edges below. Orphan
        # barrels with 0 same-package edges fold into a sibling cone.
        non_barrel_by_dir: dict[str, list[str]] = defaultdict(list)
        for rel in non_hot_files:
            if not _is_barrel(rel):
                parent = posixpath.dirname(rel)
                if parent and parent != ".":
                    non_barrel_by_dir[parent].append(rel)
        def _has_indirect_path(start: str, target: str, adj: dict[str, set[str]]) -> bool:
            queue: deque[str] = deque()
            visited: set[str] = set()
            for nxt in adj.get(start, ()):
                if nxt == target:
                    continue
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)
            while queue:
                cur = queue.popleft()
                for nxt in adj.get(cur, ()):
                    if nxt == target:
                        return True
                    if nxt not in visited and nxt != start:
                        visited.add(nxt)
                        queue.append(nxt)
            return False

        def _would_merge_create_cycle(rel_root: str, sib_root: str) -> bool:
            if rel_root == sib_root:
                return False
            adj: dict[str, set[str]] = defaultdict(set)
            for src, tgt in directed_imports:
                if src not in non_hot_set or tgt not in non_hot_set:
                    continue
                sr = uf.find(src)
                tr = uf.find(tgt)
                if sr != tr:
                    adj[sr].add(tr)
            return _has_indirect_path(rel_root, sib_root, adj) or _has_indirect_path(
                sib_root, rel_root, adj
            )

        for rel in non_hot_files:
            if not _is_barrel(rel):
                continue
            parent = posixpath.dirname(rel)
            if parent in ("", "."):
                continue
            members = barrel_same_pkg_members.get(rel)
            if members:
                distinct_roots = {uf.find(m) for m in members}
                if len(distinct_roots) == 1:
                    target_member = sorted(members)[0]
                    if not _would_merge_create_cycle(uf.find(rel), uf.find(target_member)):
                        uf.union(rel, target_member)
            else:
                siblings = non_barrel_by_dir.get(parent)
                if siblings:
                    rel_root = uf.find(rel)
                    for sib in sorted(siblings):
                        if not _would_merge_create_cycle(rel_root, uf.find(sib)):
                            uf.union(rel, sib)
                            break

        clusters_by_root: dict[str, list[str]] = defaultdict(list)
        for rel in non_hot_files:
            clusters_by_root[uf.find(rel)].append(rel)
    else:
        uf = _UnionFind(non_hot_files)
        dir_first: dict[str, str] = {}
        for rel in non_hot_files:
            parent = posixpath.dirname(rel)
            if parent and parent != ".":
                if parent in dir_first:
                    uf.union(dir_first[parent], rel)
                else:
                    dir_first[parent] = rel
        for a, b in sorted(ast_edges | strong_comod_edges):
            if a in non_hot_set and b in non_hot_set:
                uf.union(a, b)
        clusters_by_root = defaultdict(list)
        for rel in non_hot_files:
            clusters_by_root[uf.find(rel)].append(rel)

    # Order lanes: Stage-0 Strangler-Fig lanes FIRST, then Stage-3 micro-lanes
    lane_file_groups: list[list[str]] = []
    for hl in hot_locks:
        lane_file_groups.append([hl["path"]])
    micro_groups = [sorted(g) for g in sorted(clusters_by_root.values(), key=lambda g: g[0])]
    for g in micro_groups:
        lane_file_groups.append(g)

    compiled_globs = _compile_disjoint_globs(lane_file_groups)

    signals, repo_stack, archetypes, infer_fn, discover_fn = _load_specialization_context(root)

    # Build Stage-0 lanes first and map hot_lock_path -> stage0_slot
    stage0_lanes: list[dict[str, Any]] = []
    hot_lock_to_slot: dict[str, str] = {}
    s0_pad = max(2, len(str(max(1, len(hot_locks)))))

    for idx, hl in enumerate(hot_locks, start=1):
        path = hl["path"]
        slug = _make_slug(posixpath.splitext(posixpath.basename(path))[0] or path)
        slot = f"stage0-{idx:0{s0_pad}d}-{slug}"
        globs = compiled_globs[idx - 1]
        title = f"Stage-0 Strangler Pre-Split: {path}"
        squad_binding = _bind_lane_to_squad(
            root=root,
            lane_slot=slot,
            lane_title=title,
            lane_files=[path],
            owned_globs=globs,
            signals=signals,
            repo_stack=repo_stack,
            archetypes=archetypes,
            infer_fn=infer_fn,
            discover_fn=discover_fn,
            epic_description=epic_description,
            is_stage0_strangler=True,
        )
        apply_argv = ["fractalpus", "architect", "apply"]
        if path.startswith("-"):
            apply_argv.append("--")
        apply_argv.append(path)
        lane_obj: dict[str, Any] = {
            "slot": slot,
            "stage": 0,
            "is_stage0_strangler_lane": True,
            "title": title,
            "files": [path],
            "owned_globs": globs,
            "depends_on": [],
            "architect_apply_argv": apply_argv,
            "architect_apply_command": _render_apply_command(apply_argv),
            "lines": hl["lines"],
            "import_fan_in": hl["import_fan_in"],
            "commit_touches": hl["commit_touches"],
            "is_dispatch_hub": hl["is_dispatch_hub"],
            "hot_lock_reasons": hl["hot_lock_reasons"],
            "proposed_cells": hl["proposed_cells"],
            "strangler_plan": hl["strangler_plan"],
            "squad_binding": squad_binding,
        }
        lane_obj["brief_markdown"] = _render_lane_brief(
            lane_obj,
            epic_description=epic_description,
            epic_issue=epic_issue,
        )
        stage0_lanes.append(lane_obj)
        hot_lock_to_slot[path] = slot

    # Build Stage-3 micro-lanes with depends_on pointing to Stage-0 locks they import
    # and acyclic cross-lane barrel edges serialized via depends_on ordering.
    micro_lanes: list[dict[str, Any]] = []
    m_pad = max(2, len(str(max(1, len(micro_groups)))))
    s0_offset = len(hot_locks)

    micro_slots: list[str] = []
    file_to_micro_slot: dict[str, str] = {}
    for idx, group in enumerate(micro_groups, start=1):
        rep = group[0]
        slug = _make_slug(posixpath.splitext(posixpath.basename(rep))[0] or rep)
        slot = f"lane-{idx:0{m_pad}d}-{slug}"
        micro_slots.append(slot)
        for f in group:
            file_to_micro_slot[f] = slot

    micro_deps: dict[str, set[str]] = {slot: set() for slot in micro_slots}
    unserialized_barrel_edges: list[tuple[str, str]] = []

    def _would_create_cycle(src_slot: str, tgt_slot: str) -> bool:
        if src_slot == tgt_slot:
            return True
        stack = [tgt_slot]
        visited: set[str] = set()
        while stack:
            cur = stack.pop()
            if cur == src_slot:
                return True
            if cur in visited:
                continue
            visited.add(cur)
            stack.extend(micro_deps.get(cur, ()))
        return False

    def _is_cross_lane_barrel(path: str) -> bool:
        base = posixpath.basename(path).lower()
        if base not in BARREL_BASENAMES:
            return False
        if base == "__init__.py" and posixpath.dirname(path) in ("", "."):
            return False
        return True

    for src, tgt in sorted(directed_imports):
        src_slot = file_to_micro_slot.get(src)
        tgt_slot = file_to_micro_slot.get(tgt)
        if not src_slot or not tgt_slot or src_slot == tgt_slot:
            continue
        src_is_barrel = _is_cross_lane_barrel(src)
        tgt_is_barrel = _is_cross_lane_barrel(tgt)
        if src_is_barrel or tgt_is_barrel:
            if not _would_create_cycle(src_slot, tgt_slot):
                micro_deps[src_slot].add(tgt_slot)
            else:
                unserialized_barrel_edges.append((src, tgt))

    for idx, group in enumerate(micro_groups, start=1):
        globs = compiled_globs[s0_offset + idx - 1]
        rep = group[0]
        slot = micro_slots[idx - 1]
        title = (
            f"Micro-Lane: {rep}"
            if len(group) == 1
            else f"Micro-Lane: {rep} (+{len(group) - 1} coupled)"
        )
        deps_set: set[str] = set(micro_deps[slot])
        for f in group:
            for src, tgt in directed_imports:
                if src == f and tgt in hot_lock_to_slot:
                    deps_set.add(hot_lock_to_slot[tgt])
        depends_on = sorted(deps_set)

        squad_binding = _bind_lane_to_squad(
            root=root,
            lane_slot=slot,
            lane_title=title,
            lane_files=group,
            owned_globs=globs,
            signals=signals,
            repo_stack=repo_stack,
            archetypes=archetypes,
            infer_fn=infer_fn,
            discover_fn=discover_fn,
            epic_description=epic_description,
            is_stage0_strangler=False,
        )
        lane_obj = {
            "slot": slot,
            "stage": 3,
            "is_stage0_strangler_lane": False,
            "title": title,
            "files": group,
            "owned_globs": globs,
            "depends_on": depends_on,
            "squad_binding": squad_binding,
        }
        lane_obj["brief_markdown"] = _render_lane_brief(
            lane_obj,
            epic_description=epic_description,
            epic_issue=epic_issue,
        )
        micro_lanes.append(lane_obj)

    all_lanes = [*stage0_lanes, *micro_lanes]

    # Fail-closed disjointness verification
    named_globs = [(str(ln["slot"]), list(ln["owned_globs"])) for ln in all_lanes]
    _verify_all_lanes_disjoint(named_globs)

    # AST Conflict Cone Audit
    cone_input = [{"lane": ln["slot"], "owned_globs": ln["owned_globs"]} for ln in all_lanes]
    try:
        cone_raw = ast_conflict_cones.compute_conflict_cones(
            root,
            cone_input,
            exclude_tests=not include_tests,
            emit_ledger=should_emit,
        )
        cones = cone_raw["cones"]
        if (
            {cone["lane"] for cone in cones} != {lane["slot"] for lane in all_lanes}
            or not isinstance(cone_raw["safe_for_parallel_dispatch"], bool)
        ):
            raise ValueError("Incomplete conflict cone analysis")
        stage2_cone_audit = {
            "high_risk_pairs": [
                pair for pair in cone_raw["conflict_pairs"] if float(pair["risk_score"]) >= 55.0
            ],
            "cone_count": len(cones),
            "symbols_indexed": int(cone_raw["files_indexed"]),
            "safe_for_parallel_dispatch": cone_raw["safe_for_parallel_dispatch"],
            "max_risk_score": round(float(cone_raw["max_risk_score"]), 2),
            "overall_risk_band": cone_raw["overall_risk_band"],
        }
    except Exception as exc:  # noqa: BLE001
        stage2_cone_audit = {
            "high_risk_pairs": [],
            "cone_count": 0,
            "symbols_indexed": 0,
            "safe_for_parallel_dispatch": False,
            "max_risk_score": None,
            "overall_risk_band": "unknown",
            "error": f"{type(exc).__name__}: {exc}",
        }

    if unserialized_barrel_edges:
        stage2_cone_audit["safe_for_parallel_dispatch"] = False
        edge_labels = [f"{s} -> {t}" for s, t in unserialized_barrel_edges]
        stage2_cone_audit["unserialized_barrel_edges"] = edge_labels
        prev_err = str(stage2_cone_audit.get("error") or "").strip()
        detail = f"cyclic cross-lane barrel edges cannot be serialized: {edge_labels}"
        stage2_cone_audit["error"] = f"{prev_err}; {detail}" if prev_err else detail

    # Squad binding summary
    unique_squads: list[str] = []
    seen_squads: set[str] = set()
    warning_count = 0
    for lane in all_lanes:
        sb = lane.get("squad_binding") if isinstance(lane.get("squad_binding"), Mapping) else {}
        sid = str(sb.get("squad_id") or "")
        if sid and sid not in seen_squads:
            seen_squads.add(sid)
            unique_squads.append(sid)
        warning_count += len(sb.get("warnings") or [])

    squad_binding_summary = {
        "total_bound": len(all_lanes),
        "warning_count": warning_count,
        "unique_squads_used": unique_squads,
        "catalog_size": len(archetypes),
    }

    cone_succeeded = "error" not in stage2_cone_audit
    has_unserialized_barrel_edges = bool(unserialized_barrel_edges)
    publishable = cone_succeeded and not has_unserialized_barrel_edges
    manifest_publishable = publishable

    # A standalone bus consumer reads the brief from disk, even if it also
    # receives inline markdown. Keep worker output separate for each launch.
    written_artifacts = {"briefs": []}
    if output_dir is not None:
        launch_dir = Path(output_dir).resolve()
    elif briefs_dir is not None:
        launch_dir = Path(briefs_dir).resolve()
    elif bus_manifest_out is not None:
        launch_dir = Path(bus_manifest_out).absolute().parent / run_id
    elif dry_run:
        launch_dir = root / run_id
    else:
        launch_dir = Path(tempfile.mkdtemp(prefix="wave-compile-")).resolve()

    target_briefs_dir = Path(briefs_dir).resolve() if briefs_dir is not None else launch_dir / "briefs"
    for lane in all_lanes:
        brief_file = target_briefs_dir / f"{lane['slot']}.md"
        worker_dir = launch_dir / "workers" / run_id / lane["slot"]
        lane["brief_path"] = brief_file.as_posix()
        lane["output_dir"] = worker_dir.as_posix()
        if not dry_run and publishable:
            worker_dir.mkdir(parents=True, exist_ok=True)
            written_artifacts["briefs"].append(_atomic_write_text(brief_file, lane["brief_markdown"]))

    # Dual emitters
    board_apply_plan = _build_board_apply_plan(
        epic_description=epic_description,
        epic_issue_int=epic_issue_int,
        stage0_lanes=stage0_lanes,
        micro_lanes=micro_lanes,
        repo_slug=repo_slug,
    )
    bus_launch_manifest = _build_bus_launch_manifest(
        run_id=run_id,
        root=root,
        epic_issue_int=epic_issue_int,
        parent_cid=parent_cid_str,
        granularity=granularity,
        stage0_lanes=stage0_lanes,
        micro_lanes=micro_lanes,
        repo_slug=repo_slug,
        voi_priority_map=stage1_voi.get("priority_risk_map"),
    )

    stage2_contention = {
        "hot_lock_count": len(stage0_lanes),
        "hot_lock_paths": [ln["files"][0] for ln in stage0_lanes],
        "ast_edge_count": len(ast_edges),
        "comod_edge_count": len(strong_comod_edges),
        "swarm_parallelism_score": scan_report.get("swarm_parallelism_score") if isinstance(scan_report, Mapping) else None,
        "amdahl_serial_fraction_est": scan_report.get("amdahl_serial_fraction_est") if isinstance(scan_report, Mapping) else None,
    }
    native_scan_used = bool(native_meta.get("used_native", False))
    native_summary = {
        "used_native": native_scan_used,
        "scan_used_native": native_scan_used,
        "partition_engine": "python_fallback",
        "engine": str(native_meta.get("engine") or "python_fallback"),
        "parity_ok": bool(native_meta.get("parity_ok", False)),
        "elapsed_ms": float(native_meta.get("elapsed_ms") or 0.0),
        "fallback_reason": native_meta.get("fallback_reason"),
        "binary_sha256": native_meta.get("binary_sha256"),
    }
    # compile_parallel_wave partitions lanes in Python (with AST conflict cones), so report
    # execution_dag provenance honestly as python_fallback instead of claiming native_blood.
    dag_native_meta = {
        "engine": "python_fallback",
        "used_native": False,
        "elapsed_ms": native_summary["elapsed_ms"],
        "fallback_reason": (
            "python_partition_with_ast_cones"
            if native_scan_used
            else native_summary["fallback_reason"]
        ),
        "binary_sha256": native_summary["binary_sha256"],
    }
    disjoint_ok = not has_unserialized_barrel_edges
    execution_dag = _build_execution_dag_from_report(
        all_lanes,
        disjoint_verified=disjoint_ok,
        overlap_count=0,
        stage2_cone_audit=stage2_cone_audit,
        stage2_contention=stage2_contention,
        native_meta=dag_native_meta,
    )
    disjoint_arbiter_s0 = predict_wave_merge_conflicts_s0(
        all_lanes,
        repo_root=root,
        prefer_native=prefer_native,
    )
    bus_launch_manifest.setdefault("metadata", {}).update(
        {
            "execution_dag_engine": execution_dag.engine,
            "used_native_architect": execution_dag.used_native,
            "disjoint_arbiter_backend": str(
                disjoint_arbiter_s0.get("backend") or "python_fallback"
            ),
        }
    )
    report = {
        "schema_version": SCHEMA_VERSION,
        "ok": publishable,
        "dry_run": dry_run,
        "repo_root": root.as_posix(),
        "epic_description": epic_description,
        "epic_issue": epic_issue,
        "granularity": granularity,
        "file_count": len(files),
        "lane_count": len(all_lanes),
        "stage0_strangler_count": len(stage0_lanes),
        "micro_lane_count": len(micro_lanes),
        "disjoint_verified": disjoint_ok,
        "overlap_count": 0,
        "languages": languages,
        "stage1_voi": stage1_voi,
        "stage2_contention": stage2_contention,
        "stage2_cone_audit": stage2_cone_audit,
        "stage0_strangler_lanes": stage0_lanes,
        "micro_lanes": micro_lanes,
        "squad_binding_summary": squad_binding_summary,
        "native_architect": native_summary,
        "disjoint_arbiter_s0": disjoint_arbiter_s0,
        "execution_dag": execution_dag.to_dict(),
        "board_apply_plan": board_apply_plan,
        "bus_launch_manifest": bus_launch_manifest,
        "written_artifacts": written_artifacts,
        "capability_ledger_receipt": ledger_receipt,
    }

    if not dry_run:
        if publishable:
            if not manifest_publishable:
                written_artifacts["bus_launch_manifest_suppressed"] = True
            _write_wave_artifacts(
                report,
                output_dir,
                board_plan_out,
                bus_manifest_out,
                suppress_manifest=not manifest_publishable,
            )
        if should_emit:
            eff_ok = bool(files and all_lanes and publishable and ledger_receipt.get("invoked_event_id"))
            if eff_ok:
                _emit_ledger_event(
                    ledger_receipt,
                    "effective",
                    granularity=granularity,
                    file_count=len(files),
                    lane_count=len(all_lanes),
                    stage0_strangler_count=len(stage0_lanes),
                    micro_lane_count=len(micro_lanes),
                )
            _emit_architect_decision_effect(
                action="compile_parallel_wave",
                consumer_id="fractalpus.architect.cli:wave-compile",
                activation_mechanism="fractalpus.architect.wave_compiler:compile_parallel_wave",
                before=f"files={len(files)}",
                after=(
                    f"lanes={len(all_lanes)}:stage0={len(stage0_lanes)}:micro={len(micro_lanes)}"
                    if eff_ok
                    else f"blocked:cone_succeeded={cone_succeeded}"
                ),
                receipt_id=str(ledger_receipt.get("execution_id") or run_id),
                effective=eff_ok,
                ops_dir=root / ".ops",
                detail={
                    "granularity": granularity,
                    "file_count": len(files),
                    "lane_count": len(all_lanes),
                    "stage0_strangler_count": len(stage0_lanes),
                    "micro_lane_count": len(micro_lanes),
                    "cone_succeeded": cone_succeeded,
                },
            )

    return report


def predict_wave_merge_conflicts_s0(
    lanes: Sequence[Mapping[str, Any]],
    *,
    active_locks: Sequence[Mapping[str, Any]] | None = None,
    repo_root: str | Path | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Predict cross-lane ownership overlaps and merge conflicts via Blood S0 arbiter."""
    from fractalpus.bus.shatter import arbitrate_lanes_disjoint_s0

    return arbitrate_lanes_disjoint_s0(
        lanes,
        active_locks=active_locks,
        repo_root=repo_root,
        prefer_native=prefer_native,
    )


def format_wave_compile_summary(report: Mapping[str, Any]) -> str:
    """Format a concise human-readable summary of a ``compile_parallel_wave`` report."""
    repo_root = str(report.get("repo_root") or "")
    granularity = str(report.get("granularity") or "micro")
    file_count = int(report.get("file_count") or 0)
    lane_count = int(report.get("lane_count") or 0)
    s0_count = int(report.get("stage0_strangler_count") or 0)
    micro_count = int(report.get("micro_lane_count") or 0)
    disjoint = bool(report.get("disjoint_verified", False))
    overlaps = int(report.get("overlap_count") or 0)
    voi = report.get("stage1_voi") if isinstance(report.get("stage1_voi"), Mapping) else {}
    cone = report.get("stage2_cone_audit") if isinstance(report.get("stage2_cone_audit"), Mapping) else {}
    squads = report.get("squad_binding_summary") if isinstance(report.get("squad_binding_summary"), Mapping) else {}

    lines = [
        f"Wave Compile Summary ({granularity}): {file_count} files -> {lane_count} lanes "
        f"({s0_count} Stage-0 strangler, {micro_count} micro-lanes)",
        f"Repo: {repo_root}",
        f"Disjoint: {'OK' if disjoint else 'FAILED'} (overlaps={overlaps})",
        f"Engine: {(report.get('native_architect') or {}).get('engine', 'python_fallback')} "
        f"(native={bool((report.get('native_architect') or {}).get('used_native', False))})",
        f"Stage-1 VoI: selected={voi.get('selected_count', 0)}, "
        f"skipped={voi.get('skipped_count', 0)}, "
        f"token_reduction={voi.get('token_reduction_pct', 0.0)}%",
        f"Stage-2 Cones: risk={cone.get('overall_risk_band', 'low')} "
        f"(max={cone.get('max_risk_score', 0.0)}, high_risk_pairs={len(cone.get('high_risk_pairs') or [])})",
        f"Squads: bound={squads.get('total_bound', 0)}, "
        f"unique={len(squads.get('unique_squads_used') or [])}, "
        f"warnings={squads.get('warning_count', 0)}",
    ]
    return "\n".join(lines)


__all__ = [
    "BARREL_BASENAMES",
    "ExecutionDAG",
    "POLYGLOT_EXT_TO_LANG",
    "SCHEMA_VERSION",
    "WAVE_COMPILER_VERSION",
    "build_execution_dag",
    "compile_parallel_wave",
    "format_wave_compile_summary",
    "predict_wave_merge_conflicts_s0",
]
