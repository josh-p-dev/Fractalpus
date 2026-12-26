"""Blood Lane 3A: Octopus Brain Paired Parity & Benchmark Harness.

Real pytest suite (ZERO TDD_THEATER, zero skips when blood.exe / binary exists):
  1. Static hazard re-verification across the entire `fractalpus-native/octopus_brain/`
     crate (`*.blood` + `package.blood`):
       - 0 `std.Unsafe`
       - 0 unseeded `std.Map`, `std.Set`, `std.OrderedMap` (only `std.SecureMap`)
       - 0 production `Random.Fixed` or manual `std.crypto.*` key construction
       - 0 `.Net` capability in `package.blood`
  2. Python fallback integrity check confirming all 5 Python modules remain
     intact and importable.
  3. Compiles `octopus_brain.exe` in release mode using an isolated `--db`
     directory (or reuses a fresh prebuilt release binary when newer than all
     `.blood` sources).
  4. Exercises the REAL compiled binary across:
       - `--version` / `-V` / `version`
       - `--help` / `-h` / `help`
       - `health`
       - invalid command / missing file non-zero exit checks
       - `map-elites` (paired parity vs `fractalpus.map_elites.archive`)
       - `profile` (paired parity vs `fractalpus.cognitive_profiler` SSOT constants & budget logic)
       - `autophagy` (Python ledger reference using the TTL constants and immutable rails)
       - `compress` (paired parity vs `fractalpus.library_compressor`)
       - `synthesize` (classify, eval, synth modes; parity vs `fractalpus.invention_synthesizer`)
  5. Measures end-to-end CLI latency for both implementations on the same
     files (including process start, imports and JSON I/O), prints a Markdown table, and
     writes a JSON summary when `OCTOPUS_BRAIN_BENCH_OUT` is set.
"""
from __future__ import annotations

from collections import defaultdict
import importlib
import json
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
import time
from typing import Any

from fractalpus.cognitive_profiler import (
    DEMOTION_MAX_BAILOUT_RATE,
    DEMOTION_WINDOW_SIZE,
    PROMOTION_MAX_RESIDUAL_SLOTS,
    PROMOTION_MIN_COUNT,
    PROMOTION_MIN_PASS_RATE,
    summarize_traces,
)
from fractalpus.consolidation.autophagy import (
    DEFAULT_AUTOPHAGY_TTL_DAYS,
    DEFAULT_AUTOPHAGY_TTL_WAVES,
)
from fractalpus.invention_synthesizer import (
    ASTNode,
    MAX_AST_DEPTH,
    MAX_EVAL_STEPS,
    ast_from_dict,
    ast_to_dict,
    eval_ast,
)
from fractalpus.library_compressor import (
    LibraryCompressor,
    normalize_ast_op,
)
from fractalpus.map_elites.archive import (
    BehavioralDescriptor,
    EliteEntry,
    MapElitesArchive,
)
from fractalpus.rsi.immutable_rails import ImmutableRailViolation, check_path_immutable

if __name__ != "__main__":
    import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG_DIR = REPO_ROOT / "fractalpus-native" / "octopus_brain"
PKG_MANIFEST = PKG_DIR / "package.blood"
PREBUILT_BIN_DEFAULT = Path(
    "C:/Fractalpus-ops-fast/runs/l1_blood_3a_octopus_brain/bin/octopus_brain.exe"
)
FALLBACK_MODULES: tuple[str, ...] = (
    "fractalpus.map_elites.archive",
    "fractalpus.cognitive_profiler",
    "fractalpus.consolidation.autophagy",
    "fractalpus.library_compressor",
    "fractalpus.invention_synthesizer",
)


# ---------------------------------------------------------------------------
# Helpers: Comment Stripping, Blood Discovery, Release Binary Resolution
# ---------------------------------------------------------------------------


def _strip_comments(source: str) -> str:
    """Strip `//...` and `/*...*/` comments while preserving string literals."""
    out: list[str] = []
    i = 0
    n = len(source)
    in_str = False
    escaped = False
    in_line = False
    in_block = False

    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""

        if in_line:
            if ch == "\n":
                in_line = False
                out.append("\n")
            i += 1
            continue
        if in_block:
            if ch == "*" and nxt == "/":
                in_block = False
                i += 2
                continue
            if ch == "\n":
                out.append("\n")
            i += 1
            continue
        if in_str:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and nxt == "/":
            in_line = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block = True
            i += 2
            continue
        out.append(ch)
        i += 1

    return "".join(out)


def _find_blood_bin() -> Path | None:
    """Locate `blood.exe` dynamically without hardcoding user-local paths."""
    for env_key in ("BLOOD_BIN", "FRACTALPUS_BLOOD_BIN"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            cand = Path(raw).expanduser()
            if cand.is_file():
                return cand

    for name in ("blood.exe", "blood"):
        which_val = shutil.which(name)
        if which_val:
            cand = Path(which_val)
            if cand.is_file():
                return cand

    home = Path.home()
    candidates: list[Path] = [
        home / ".blood" / "bin" / "blood.exe",
        home / ".local" / "blood" / "blood.exe",
    ]
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        candidates.append(Path(local_app_data) / "Programs" / "Blood" / "bin" / "blood.exe")
    candidates.append(Path("D:/Fractalpus-ops/research/blood/l2_b/bin/bin/blood.exe"))

    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _is_binary_fresh(binary: Path, source_dir: Path) -> bool:
    """Return True if `binary` exists and is newer than all `*.blood` sources."""
    if not binary.is_file():
        return False
    bin_mtime = binary.stat().st_mtime
    sources = list(source_dir.glob("*.blood"))
    if not sources:
        return False
    return all(bin_mtime >= src.stat().st_mtime for src in sources)


def _run_bin(
    binary: Path,
    args: list[str],
    *,
    input_text: str | None = None,
    timeout: int = 30,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(binary), *args],
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


# ---------------------------------------------------------------------------
# Workload Builders
# ---------------------------------------------------------------------------


def _build_map_elites_workload(count: int = 40) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = [
        # Deterministic edge/tie-break probes
        {
            "candidate_id": "clamp-low",
            "payload_ref": "artifacts/clamp-low.json",
            "fitness": 0.40,
            "speed": -0.2,
            "cost": 0.0,
            "simplicity": -1.0,
            "generality": 0.05,
            "parent_id": "",
            "generation": 0,
            "mutation_operator": "seed",
        },
        {
            "candidate_id": "clamp-high",
            "payload_ref": "artifacts/clamp-high.json",
            "fitness": 0.99,
            "speed": 1.5,
            "cost": 1.0,
            "simplicity": 0.99,
            "generality": 12.0,
            "parent_id": "",
            "generation": 0,
            "mutation_operator": "seed",
        },
        {
            "candidate_id": "mid-base",
            "payload_ref": "artifacts/mid-base.json",
            "fitness": 0.70,
            "speed": 0.55,
            "cost": 0.30,
            "simplicity": 0.80,
            "generality": 0.60,
            "parent_id": "",
            "generation": 0,
            "mutation_operator": "seed",
        },
        {
            "candidate_id": "mid-hi",
            "payload_ref": "artifacts/mid-hi.json",
            "fitness": 0.85,
            "speed": 0.56,
            "cost": 0.31,
            "simplicity": 0.81,
            "generality": 0.61,
            "parent_id": "mid-base",
            "generation": 1,
            "mutation_operator": "mutate",
        },
        {
            "candidate_id": "mid-low",
            "payload_ref": "artifacts/mid-low.json",
            "fitness": 0.60,
            "speed": 0.57,
            "cost": 0.32,
            "simplicity": 0.82,
            "generality": 0.62,
            "parent_id": "mid-base",
            "generation": 1,
            "mutation_operator": "mutate",
        },
    ]
    for i in range(len(rows), count):
        rows.append(
            {
                "candidate_id": f"cand-{i:03d}",
                "payload_ref": f"artifacts/cand-{i:03d}.json",
                "fitness": round(0.25 + ((i * 37) % 70) / 100.0, 4),
                "speed": round(((i * 13) % 100) / 100.0, 4),
                "cost": round(((i * 29) % 100) / 100.0, 4),
                "simplicity": round(((i * 41) % 100) / 100.0, 4),
                "generality": round(((i * 53) % 100) / 100.0, 4),
                "parent_id": "mid-base",
                "generation": i % 5,
                "mutation_operator": "mutate",
            }
        )
    return rows


def _build_profile_workload() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    # Signature alpha: 6 passes, 0 bailouts, residual_slots=0 -> recommend_t2_promotion
    for _ in range(6):
        rows.append(
            {
                "signature": "sig_alpha",
                "guard_result": "pass",
                "failure_class": "",
                "dimension": "overlay",
                "cost_microusd": 1500,
                "residual_slots": 0,
                "is_reflex": False,
            }
        )
    # Signature beta: 20 observations, 4 bailouts (20% > 15%) -> demote / quarantine
    for i in range(20):
        is_bail = i < 4
        rows.append(
            {
                "signature": "sig_beta",
                "guard_result": "bailout" if is_bail else "pass",
                "failure_class": "timeout" if is_bail else "",
                "dimension": "reflex",
                "cost_microusd": 2000,
                "residual_slots": 1,
                "is_reflex": True,
            }
        )
    return rows


def _build_autophagy_workload() -> list[dict[str, Any]]:
    return [
        {
            "organ_id": "safety_guard",
            "path": "hooks/guard_universal_safety.py",
            "available": 1,
            "enabled": 1,
            "invoked": 0,
            "effective": 0,
            "cost_microusd": 0,
            "latency_ms": 0,
            "wave_count": 10,
            "age_days": 60,
        },
        {
            "organ_id": "effective_organ",
            "path": "fractalpus/helper.py",
            "available": 1,
            "enabled": 1,
            "invoked": 10,
            "effective": 8,
            "cost_microusd": 5000,
            "latency_ms": 120,
            "wave_count": 5,
            "age_days": 30,
        },
        {
            "organ_id": "bloat_organ",
            "path": "fractalpus/stale_organ.py",
            "available": 1,
            "enabled": 1,
            "invoked": 5,
            "effective": 0,
            "cost_microusd": 1000,
            "latency_ms": 50,
            "wave_count": 5,
            "age_days": 20,
        },
        {
            "organ_id": "young_organ",
            "path": "fractalpus/new_organ.py",
            "available": 1,
            "enabled": 1,
            "invoked": 1,
            "effective": 0,
            "cost_microusd": 0,
            "latency_ms": 0,
            "wave_count": 1,
            "age_days": 2,
        },
        {
            "organ_id": "neg_roi_organ",
            "path": "fractalpus/expensive_organ.py",
            "available": 1,
            "enabled": 1,
            "invoked": 3,
            "effective": 1,
            "cost_microusd": 2_500_000,
            "latency_ms": 100,
            "wave_count": 6,
            "age_days": 25,
        },
    ]


def _build_compress_asts() -> list[ASTNode]:
    return [
        ASTNode(
            "ADD",
            (
                ASTNode("MUL", (ASTNode("VAR", ("x",)), ASTNode("CONST", (2,)))),
                ASTNode("CONST", (1,)),
            ),
        ),
        ASTNode(
            "ADD",
            (
                ASTNode("MUL", (ASTNode("VAR", ("y",)), ASTNode("CONST", (2,)))),
                ASTNode("CONST", (5,)),
            ),
        ),
        ASTNode(
            "ADD",
            (
                ASTNode("MUL", (ASTNode("VAR", ("z",)), ASTNode("CONST", (2,)))),
                ASTNode("CONST", (9,)),
            ),
        ),
    ]


# ---------------------------------------------------------------------------
# Reference CLI used by the timed subprocess. Keep pytest out of its startup.
# ---------------------------------------------------------------------------


def _archive_reference(rows: list[dict], bins: int) -> dict:
    archive = MapElitesArchive(bins=(bins,) * 4)
    for row in rows:
        archive.insert(
            EliteEntry(
                candidate_id=row["candidate_id"],
                payload_ref=row["payload_ref"],
                fitness=row["fitness"],
                descriptor=BehavioralDescriptor.from_dict(row),
                parent_id=row["parent_id"] or None,
                generation=row["generation"],
                mutation_operator=row["mutation_operator"],
            )
        )
    metrics = archive.coverage_metrics()
    cells = []
    for coord, entry in sorted(archive.cells.items()):
        cells.append(
            {
                "cell_key": ",".join(map(str, coord)),
                "candidate_id": entry.candidate_id,
                "payload_ref": entry.payload_ref,
                "fitness": entry.fitness,
                "descriptor": entry.descriptor.to_dict(),
                "parent_id": entry.parent_id,
                "generation": entry.generation,
                "mutation_operator": entry.mutation_operator,
                "visit_count": 0,  # batch insertion only, no parent selection
            }
        )
    return {
        "bins": list(archive.bins),
        "total_insertions": metrics.total_insertions,
        "total_displacements": metrics.total_displacements,
        "total_cells": metrics.total_cells,
        "filled_cells": metrics.filled_cells,
        "coverage_ratio": metrics.coverage_ratio,
        "qd_score": metrics.qd_score,
        "max_fitness": metrics.max_fitness,
        "best_candidate_id": archive.top_elites(limit=1)[0].candidate_id,
        "cells": cells,
    }


def _profile_reference(rows: list[dict], budget: int) -> dict:
    # Adapt the CLI's compact pass/bailout records to summarize_traces.
    grouped = defaultdict(list)
    all_events = []
    clusters = {}
    for row in rows:
        event = {
            **row,
            "tier": "T2",
            "outcome_verified": row["guard_result"] == "pass",
            "binding_classification": {"residual_llm_slots": row["residual_slots"]},
        }
        grouped[row["signature"]].append(event)
        all_events.append(dict(event, signature="overall"))
        fields = ("signature", "guard_result", "failure_class")
        key = "|".join(row[field] for field in fields)
        cluster = clusters.setdefault(
            key,
            {
                "key": key,
                "count": 0,
                **{k: row[k] for k in (*fields, "dimension")},
            },
        )
        cluster["count"] += 1

    def summarize(events: list[dict]) -> dict:
        summary = next(iter(summarize_traces(events).values()))
        reflex = any(e["is_reflex"] for e in events)
        if summary.tier2_demotion_triggered and len(events) >= DEMOTION_WINDOW_SIZE:
            rec = "quarantine_reflex" if reflex else "demote_to_t1"
        elif summary.tier2_promotion_eligible:
            rec = "promote_to_t2"
        else:
            rec = "hold_inconclusive"
        window = min(DEMOTION_WINDOW_SIZE, summary.tier2_call_count)
        return {
            "total_count": summary.total_count,
            "pass_count": summary.verified_count,
            "bailout_count": sum(e["guard_result"] == "bailout" for e in events),
            "residual_slots": summary.max_residual_llm_slots,
            "window_total": window,
            "window_bailouts": round(summary.rolling_20_bailout_rate * window),
            "is_reflex": reflex,
            "cost_microusd": sum(e["cost_microusd"] for e in events),
            "recommendation": rec,
        }

    signatures = [
        {"signature": sig, **summarize(grouped[sig])} for sig in sorted(grouped)
    ]
    overall = summarize(all_events)
    spent = overall["cost_microusd"]
    return {
        "total_lines": len(rows),
        "valid_lines": len(rows),
        "malformed_lines": 0,
        "budget_microusd": budget,
        "spent_microusd": spent,
        "remaining_microusd": max(0, budget - spent),
        "budget_exceeded": spent > budget,
        "overall_recommendation": overall["recommendation"],
        "clusters": sorted(clusters.values(), key=lambda c: (-c["count"], c["key"])),
        "signatures": signatures,
    }


def _ledger_reference(rows: list[dict], min_waves: int, min_days: int) -> dict:
    """Score the complete valid ledger. Python has no single CLI for this schema."""
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["organ_id"]].append(row)
    organs = []
    for oid, events in sorted(grouped.items()):
        totals = {
            k: sum(e[k] for e in events)
            for k in (
                "available",
                "enabled",
                "invoked",
                "effective",
                "cost_microusd",
                "latency_ms",
            )
        }
        waves = max(e["wave_count"] for e in events)
        age = max(e["age_days"] for e in events)
        path = events[0]["path"]
        immutable = False
        for event in events:
            try:
                check_path_immutable(event["path"])
            except ImmutableRailViolation:
                immutable = True
                path = event["path"]
                break
        effective = totals["effective"]
        if immutable:
            verdict = "keep_immutable_rail"
        elif waves < min_waves or age < min_days:
            verdict = "observe_more"
        elif not effective:
            verdict = "flag_zero_effect_bloat"
        elif (
            totals["invoked"]
            and totals["cost_microusd"] / effective > 1_000_000
            or totals["latency_ms"] / effective > 10_000
        ):
            verdict = "flag_negative_roi"
        else:
            verdict = "keep_effective"
        organs.append(
            {
                "organ_id": oid,
                "path": path,
                **totals,
                "wave_count": waves,
                "age_days": age,
                "immutable_rail": immutable,
                "verdict": verdict,
                "compostable": verdict
                in ("flag_zero_effect_bloat", "flag_negative_roi"),
            }
        )
    return {
        "total_lines": len(rows),
        "valid_lines": len(rows),
        "malformed_lines": 0,
        "min_waves": min_waves,
        "min_days": min_days,
        "organs": organs,
    }


def _compress_reference(rows: list[dict], max_primitives: int, max_arity: int) -> dict:
    programs = [ast_from_dict(row) for row in rows]
    compressor = LibraryCompressor(
        min_utility=1.0, max_primitives=max_primitives, max_arity=max_arity
    )
    primitives, report = compressor.compress_corpus(
        programs, source_ids=[f"line_{i}" for i in range(len(programs))]
    )

    def depth(node: ASTNode) -> int:
        return 1 + max(
            (depth(x) for x in node.args if isinstance(x, ASTNode)), default=0
        )

    # The Python report's ratio uses a size proxy. Normalize both to measured depth.
    total = sum(map(depth, programs))
    return {
        "corpus_size": report.corpus_size,
        "extracted_primitives": len(primitives),
        "original_max_depth": report.original_max_depth,
        "effective_max_depth": report.effective_max_depth,
        "total_depth_saved": report.total_depth_saved,
        "compression_ratio_x100": 100 * total // (total - report.total_depth_saved),
    }


def _python_reference(command: str, path: str, *args: str) -> dict:
    rows = [
        json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()
    ]
    options = dict(zip(args[::2], args[1::2], strict=True))
    if command == "map-elites":
        return _archive_reference(rows, int(options["--bins"]))
    if command == "profile":
        return _profile_reference(rows, int(options["--budget"]))
    if command == "autophagy":
        return _ledger_reference(
            rows, int(options["--min-waves"]), int(options["--min-days"])
        )
    if command == "compress":
        return _compress_reference(
            rows, int(options["--max-primitives"]), int(options["--max-arity"])
        )
    if command == "synthesize":
        expr = ast_from_dict(rows[0])
        return {"ast": ast_to_dict(expr), "value": eval_ast(expr, {})}
    raise ValueError(command)


if __name__ == "__main__":
    print(json.dumps(_python_reference(*sys.argv[1:])))
    raise SystemExit(0)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def octopus_brain_bin(tmp_path_factory: pytest.TempPathFactory, request: pytest.FixtureRequest) -> Path:
    """Resolve a fresh compiled `octopus_brain.exe` release binary."""
    env_bin = os.environ.get("OCTOPUS_BRAIN_BIN", "").strip()
    if env_bin:
        cand = Path(env_bin).expanduser()
        if _is_binary_fresh(cand, PKG_DIR):
            return cand

    blood_bin = _find_blood_bin()
    if blood_bin is None:
        if _is_binary_fresh(PREBUILT_BIN_DEFAULT, PKG_DIR):
            return PREBUILT_BIN_DEFAULT
        pytest.skip("blood/blood.exe not found and no fresh prebuilt octopus_brain binary exists")

    out_dir = tmp_path_factory.mktemp("octopus_brain_release")
    out_exe = out_dir / ("octopus_brain.exe" if os.name == "nt" else "octopus_brain")
    db_dir = Path(os.environ.get("BLOOD_DB") or out_dir / "blood_db_bench")

    def prune_cache() -> None:
        subprocess.run(
            [str(blood_bin), "cache", "prune", "--db", str(db_dir)],
            cwd=PKG_DIR,
            timeout=120,
            check=True,
        )

    # Register before build so compiler failures also clean up their cache.
    request.addfinalizer(prune_cache)
    proc = subprocess.run(
        [
            str(blood_bin),
            "build",
            "--release",
            "--db",
            str(db_dir),
            "-o",
            str(out_exe),
        ],
        cwd=str(PKG_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )
    assert proc.returncode == 0, (
        f"blood build --release failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    assert out_exe.is_file(), f"Expected compiled binary at {out_exe}"
    return out_exe


# ---------------------------------------------------------------------------
# 1. Static Safety & Python Fallback Integrity
# ---------------------------------------------------------------------------


def test_octopus_brain_crate_safety_audit() -> None:
    assert PKG_MANIFEST.is_file(), f"Missing manifest: {PKG_MANIFEST}"
    manifest = _strip_comments(PKG_MANIFEST.read_text(encoding="utf-8"))
    assert ".Net" not in manifest, "package.blood must NOT declare .Net capability"

    blood_files = sorted(PKG_DIR.glob("*.blood"))
    assert blood_files, f"No .blood files found under {PKG_DIR}"

    unseeded_re = re.compile(r"\bstd\.(?:Map|Set|OrderedMap)\b")
    crypto_re = re.compile(r"\bstd\.crypto\.([A-Za-z0-9_]+)")

    for path in blood_files:
        code = _strip_comments(path.read_text(encoding="utf-8"))
        assert "std.Unsafe" not in code, f"Forbidden std.Unsafe in {path.name}"

        bad_collections = unseeded_re.findall(code)
        assert not bad_collections, (
            f"Unseeded std collection(s) {bad_collections} in {path.name}"
        )

        test_source = path.name.endswith("_tests.blood")
        if not test_source:
            assert "Random.Fixed" not in code, f"Fixed production entropy in {path.name}"
        crypto_syms = crypto_re.findall(code)
        unaudited = [sym for sym in crypto_syms if not (test_source and sym == "SipKey")]
        assert not unaudited, (
            f"Unaudited std.crypto symbol(s) {unaudited} in {path.name}; "
            "production SecureMaps must use fresh OS entropy"
        )


def test_python_fallback_modules_intact() -> None:
    for mod_name in FALLBACK_MODULES:
        mod = importlib.import_module(mod_name)
        assert mod is not None, f"Failed to import fallback module {mod_name}"

    assert MAX_AST_DEPTH == 10
    assert MAX_EVAL_STEPS == 512
    assert normalize_ast_op("  ADD  ") == "add"
    assert PROMOTION_MIN_COUNT == 5
    assert round(PROMOTION_MIN_PASS_RATE * 100) == 95
    assert PROMOTION_MAX_RESIDUAL_SLOTS == 1
    assert DEMOTION_WINDOW_SIZE == 20
    assert round(DEMOTION_MAX_BAILOUT_RATE * 100) == 15
    assert DEFAULT_AUTOPHAGY_TTL_WAVES == 3
    assert DEFAULT_AUTOPHAGY_TTL_DAYS == 14


# ---------------------------------------------------------------------------
# 2. CLI Surface, Health, and Invalid-Arg Handling
# ---------------------------------------------------------------------------


def test_cli_version_help_health_and_errors(octopus_brain_bin: Path, tmp_path: Path) -> None:
    for flag in ("--version", "-V", "version"):
        res = _run_bin(octopus_brain_bin, [flag])
        assert res.returncode == 0, f"{flag} failed: {res.stderr}"
        assert "fractalpus-octopus-brain" in res.stdout
        assert "0.0.23" in res.stdout

    for flag in ("--help", "-h", "help"):
        res = _run_bin(octopus_brain_bin, [flag])
        assert res.returncode == 0, f"{flag} failed: {res.stderr}"
        for sub in ("health", "compress", "synthesize", "map-elites", "profile", "autophagy"):
            assert sub in res.stdout, f"Missing subcommand {sub!r} in --help output"

    health = _run_bin(octopus_brain_bin, ["health"])
    assert health.returncode == 0, f"health failed: {health.stderr}"
    payload = json.loads(health.stdout)
    assert payload["crate"] == "fractalpus_octopus_brain"
    assert payload["blood_version"] == "0.0.23"
    assert ".Net" not in payload["caps"]
    assert payload["zero_unsafe"] is True
    assert payload["secure_map"] is True
    assert set(payload["modules"]) == {
        "library_compressor",
        "invention_synthesizer",
        "map_elites",
        "cognitive_profiler",
        "autophagy",
    }

    bad_cmd = _run_bin(octopus_brain_bin, ["no-such-command"])
    assert bad_cmd.returncode != 0

    missing_file = _run_bin(
        octopus_brain_bin, ["profile", str(tmp_path / "does_not_exist.jsonl")]
    )
    assert missing_file.returncode != 0


def test_map_elites_get_cell_replays_batch(octopus_brain_bin: Path, tmp_path: Path) -> None:
    rows = _build_map_elites_workload(5)
    path = tmp_path / "elites.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    args = ["map-elites", str(path), "--bins", "4", "--seed", "7"]
    batch = _run_bin(octopus_brain_bin, args)
    assert batch.returncode == 0, batch.stderr
    cells = {cell["cell_key"]: cell for cell in json.loads(batch.stdout)["archive"]["cells"]}
    assert cells["0,0,0,0"]["candidate_id"] == "clamp-low"
    assert cells["2,1,3,2"]["candidate_id"] == "mid-hi"
    for key in ("0,0,0,0", "2,1,3,2", "1,1,1,1"):
        lookup = _run_bin(octopus_brain_bin, [*args, "--get-cell", key])
        assert lookup.returncode == 0, lookup.stderr
        assert json.loads(lookup.stdout) == {
            "schema_version": "fractalpus.map_elites.cell.v1",
            "cell_key": key,
            "occupied": key in cells,
            "entry": cells.get(key),
        }


# ---------------------------------------------------------------------------
# 3. Paired Semantic Parity + Wall-Clock Benchmark Suite
# ---------------------------------------------------------------------------


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text(
        "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows),
        encoding="utf-8",
    )


def test_compression_primitive_and_depth(
    octopus_brain_bin: Path, tmp_path: Path
) -> None:
    corpus = tmp_path / "corpus.jsonl"
    args = ["compress", str(corpus), "--max-primitives", "8", "--max-arity", "4"]
    _write_jsonl(corpus, [{"op": "CONST", "args": [17]}])
    missing = _run_bin(octopus_brain_bin, [*args, "--primitive-json"])
    assert missing.returncode == 1
    assert "no primitive extracted" in missing.stderr
    assert not missing.stdout.strip()

    # A binary call with one argument is still depth two, even after extraction.
    shallow = [
        ASTNode("ADD", (ASTNode("VAR", ("x",)), ASTNode("CONST", (n,)))) for n in (1, 2)
    ]
    _write_jsonl(corpus, list(map(ast_to_dict, shallow)))
    result = _run_bin(octopus_brain_bin, args)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["extracted_primitives"] == 1
    assert report["original_max_depth"] == report["effective_max_depth"] == 2
    assert report["total_depth_saved"] == 0
    assert report["compression_ratio_x100"] == 100

    # A real, repeated MUL becomes a nullary call, but the other branch
    # remains just as deep. Neither receipt may claim a depth reduction.
    shared = ASTNode("MUL", (ASTNode("CONST", (2,)), ASTNode("CONST", (3,))))
    balanced = [
        ASTNode("ADD", (shared, ASTNode(op, (ASTNode("CONST", (4,)), ASTNode("CONST", (5,))))))
        for op in ("SUB", "MOD")
    ]
    _write_jsonl(corpus, list(map(ast_to_dict, balanced)))
    one = ["compress", str(corpus), "--max-primitives", "1"]
    summary = _run_bin(octopus_brain_bin, one)
    primitive = _run_bin(octopus_brain_bin, [*one, "--primitive-json"])
    assert summary.returncode == primitive.returncode == 0
    report = json.loads(summary.stdout)
    assert report["original_max_depth"] == report["effective_max_depth"] == 3
    assert report["total_depth_saved"] == 0
    assert report["compression_ratio_x100"] == 100
    extracted = json.loads(primitive.stdout)
    assert extracted["body"] == ast_to_dict(shared)
    assert extracted["depth_saved"] == 0

    programs = _build_compress_asts()
    _write_jsonl(corpus, list(map(ast_to_dict, programs)))
    compressor = LibraryCompressor(min_utility=1.0, max_primitives=8, max_arity=4)
    primitives, _ = compressor.compress_corpus(
        programs, source_ids=["line_0", "line_1", "line_2"]
    )
    result = _run_bin(octopus_brain_bin, args)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    result = _run_bin(octopus_brain_bin, [*args, "--primitive-json"])
    assert result.returncode == 0, result.stderr
    actual = json.loads(result.stdout)
    expected = primitives[0]
    assert actual["primitive_id"] == report["primitive_ids"][0]
    assert actual["body"] == ast_to_dict(expected.body)
    assert actual["arity"] == expected.arity
    assert actual["source_capsule_ids"] == list(expected.source_capsule_ids)
    assert actual["compression_utility_x100"] == int(expected.compression_utility * 100)
    assert actual["depth_saved"] == 1


def test_paired_parity_and_benchmark(octopus_brain_bin: Path, tmp_path: Path) -> None:
    bench_rows = []

    def benchmark(name: str, command: str, rows: list[dict], *options: str) -> dict:
        path = tmp_path / f"{command}.jsonl"
        _write_jsonl(path, rows)
        args = [command, str(path), *options]
        runners = {
            "blood": [str(octopus_brain_bin)],
            "python": [sys.executable, "-B", str(Path(__file__).resolve())],
        }
        timings = {"blood": [], "python": []}
        outputs = {}
        env = {**os.environ, "PYTHONPATH": os.pathsep.join((str(REPO_ROOT), *sys.path))}
        for iteration in range(4):  # warmup followed by three paired samples
            for label, runner in runners.items():
                start = time.perf_counter()
                proc = subprocess.run(
                    [*runner, *args],
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=30,
                    check=False,
                )
                assert proc.returncode == 0, f"{label} {command}: {proc.stderr}"
                outputs[label] = json.loads(proc.stdout)
                elapsed = (time.perf_counter() - start) * 1000
                if iteration:
                    timings[label].append(elapsed)
            blood, expected = outputs["blood"], outputs["python"]
            actual = blood
            if command == "map-elites":
                assert blood["schema_version"] == "fractalpus.map_elites.batch.v1"
                assert blood["parse_errors"] == 0
                assert blood["selected_parent_id"] is None
                assert blood["accepted_count"] == expected["total_displacements"]
                assert (
                    blood["rejected_count"]
                    == len(rows) - expected["total_displacements"]
                )
                actual = blood["archive"]
                expected["qd_score"] = pytest.approx(
                    expected["qd_score"], abs=1e-11, rel=1e-9
                )
            if command in ("autophagy", "profile"):
                assert actual == expected
            else:
                assert {k: actual[k] for k in expected} == expected

        blood_ms = statistics.median(timings["blood"])
        py_ms = statistics.median(timings["python"])
        bench_rows.append(
            {
                "workload": name,
                "blood_ms": blood_ms,
                "python_ms": py_ms,
                "speedup_x": py_ms / blood_ms,
                "parity": ", ".join(expected),
            }
        )
        return blood

    # Disable parent sampling for both batch insertion workloads.
    archive = benchmark(
        "map-elites (40 items, 4^4 grid)",
        "map-elites",
        _build_map_elites_workload(40),
        "--bins",
        "4",
        "--strategy",
        "",
        "--seed",
        "42",
    )
    assert archive["archive"]["best_candidate_id"] == "clamp-high"

    benchmark(
        "profile (26 JSONL traces)",
        "profile",
        _build_profile_workload(),
        "--budget",
        "100000",
    )

    ledger = _build_autophagy_workload()
    # Split across records so a per-line scorer cannot pass the aggregate check.
    ledger.append({**ledger[1], "effective": 0, "invoked": 2, "cost_microusd": 500})
    scored = benchmark(
        "autophagy (6 records, 5 organs)",
        "autophagy",
        ledger,
        "--min-waves",
        str(DEFAULT_AUTOPHAGY_TTL_WAVES),
        "--min-days",
        str(DEFAULT_AUTOPHAGY_TTL_DAYS),
    )
    assert {o["organ_id"]: o["verdict"] for o in scored["organs"]} == {
        "safety_guard": "keep_immutable_rail",
        "effective_organ": "keep_effective",
        "bloat_organ": "flag_zero_effect_bloat",
        "young_organ": "observe_more",
        "neg_roi_organ": "flag_negative_roi",
    }

    compressed = benchmark(
        "compress (3 ASTs, full corpus)",
        "compress",
        list(map(ast_to_dict, _build_compress_asts())),
        "--max-primitives",
        "8",
        "--max-arity",
        "4",
    )
    assert compressed["schema_version"] == "fractalpus.octopus_brain.compress.v1"
    assert (
        len(set(compressed["primitive_ids"])) == compressed["extracted_primitives"] == 2
    )
    assert compressed["total_depth_saved"] == 3

    # --- 5. synthesize (classify + eval + synth) ---
    synth_eval_ast = ASTNode(
        "IF",
        (
            ASTNode("GT", (ASTNode("CONST", (4,)), ASTNode("CONST", (0,)))),
            ASTNode(
                "ADD",
                (
                    ASTNode("MUL", (ASTNode("CONST", (4,)), ASTNode("CONST", (3,)))),
                    ASTNode("CONST", (1,)),
                ),
            ),
            ASTNode("CONST", (0,)),
        ),
    )
    classify_b_file = tmp_path / "synth_classify_b.json"
    classify_b_file.write_text(
        json.dumps({"tool_name": "stripe_charge", "target_hint": "payment_checkout"}),
        encoding="utf-8",
    )

    synth_examples_file = tmp_path / "synth_examples.json"
    synth_examples_file.write_text(
        json.dumps(
            {
                "slug": "double-x",
                "examples": [
                    {"x": 0, "y": 0, "expected": 0},
                    {"x": 3, "y": 0, "expected": 6},
                    {"x": 5, "y": 0, "expected": 10},
                ],
            }
        ),
        encoding="utf-8",
    )

    blood_eval = benchmark(
        "synthesize (IF/GT/MUL/ADD eval)", "synthesize", [ast_to_dict(synth_eval_ast)]
    )
    assert blood_eval["mode"] == "eval"
    assert blood_eval["valid"] is True
    assert blood_eval["value"] == 13
    assert 0 < blood_eval["steps_used"] <= MAX_EVAL_STEPS

    classify_b_proc = _run_bin(octopus_brain_bin, ["synthesize", str(classify_b_file)])
    assert classify_b_proc.returncode == 0, (
        f"synthesize classify failed: {classify_b_proc.stderr}"
    )
    classify_b_out = json.loads(classify_b_proc.stdout)
    assert classify_b_out["mode"] == "classify"
    assert classify_b_out["tier"] == "TierB_RequireHumanApproval"
    assert classify_b_out["allowed"] is False

    synth_proc = _run_bin(octopus_brain_bin, ["synthesize", str(synth_examples_file)])
    assert synth_proc.returncode == 0, f"synthesize synth failed: {synth_proc.stderr}"
    synth_out = json.loads(synth_proc.stdout)
    assert synth_out["slug"] == "double-x"
    assert synth_out["verified"] is True
    assert synth_out["tier"] == "TierA_PureLocal"

    # Print structured Markdown benchmark table
    lines = [
        "",
        "| Workload | Blood CLI (median ms) | Python CLI (median ms) | Ratio (Py/Blood) | Parity |",
        "|---|---:|---:|---:|---|",
    ]
    for row in bench_rows:
        lines.append(
            f"| {row['workload']} | {row['blood_ms']:.3f} | {row['python_ms']:.3f} "
            f"| {row['speedup_x']:.2f}x | {row['parity']} |"
        )
    print("\n".join(lines))

    out_path = os.environ.get("OCTOPUS_BRAIN_BENCH_OUT", "").strip()
    if out_path:
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(
            json.dumps(
                {
                    "schema_version": "fractalpus.octopus_brain.bench.v1",
                    "binary": str(octopus_brain_bin),
                    "note": "Both include subprocess startup, imports, file I/O and JSON parsing. Parity lists compared fields.",
                    "results": bench_rows,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
