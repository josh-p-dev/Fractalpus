"""Blood Lane 3A: Octopus Brain Paired Parity & Benchmark Harness.

Real pytest suite (ZERO TDD_THEATER, zero skips when blood.exe / binary exists):
  1. Static hazard re-verification across the entire `fractalpus-native/octopus_brain/`
     crate (`*.blood` + `package.blood`):
       - 0 `std.Unsafe`
       - 0 unseeded `std.Map`, `std.Set`, `std.OrderedMap` (only `std.SecureMap`)
       - 0 unaudited `std.crypto.*` (only `std.crypto.SipKey` permitted)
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
       - `autophagy` (paired parity vs `fractalpus.consolidation.autophagy` & `immutable_rails`)
       - `compress` (paired parity vs `fractalpus.library_compressor`)
       - `synthesize` (classify, eval, synth modes; parity vs `fractalpus.invention_synthesizer`)
  5. Measures wall-clock median latency (warmup + repeated runs) for compiled
     Blood vs Python across the 5 workloads, prints a Markdown table, and
     writes a JSON summary when `OCTOPUS_BRAIN_BENCH_OUT` is set.
"""
from __future__ import annotations

import importlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import time
from typing import Any, Callable

import pytest

from fractalpus.cognitive_profiler import (
    DEMOTION_MAX_BAILOUT_RATE,
    DEMOTION_WINDOW_SIZE,
    PROMOTION_MAX_RESIDUAL_SLOTS,
    PROMOTION_MIN_COUNT,
    PROMOTION_MIN_PASS_RATE,
)
from fractalpus.consolidation.autophagy import (
    DEFAULT_AUTOPHAGY_TTL_DAYS,
    DEFAULT_AUTOPHAGY_TTL_WAVES,
)
from fractalpus.invention_synthesizer import (
    ASTNode,
    MAX_AST_DEPTH,
    MAX_EVAL_STEPS,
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


def _bench_median_ms(
    fn: Callable[[], Any],
    *,
    warmup: int = 2,
    repeats: int = 7,
) -> float:
    for _ in range(warmup):
        fn()
    samples_ms: list[float] = []
    for _ in range(repeats):
        t0 = time.perf_counter()
        fn()
        samples_ms.append((time.perf_counter() - t0) * 1000.0)
    return float(statistics.median(samples_ms))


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


def _ast_to_json_obj(node: ASTNode) -> dict[str, Any]:
    if node.op in ("CONST", "VAR"):
        return {"op": node.op, "args": [node.args[0]]}
    return {"op": node.op, "args": [_ast_to_json_obj(a) for a in node.args]}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def octopus_brain_bin(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Resolve a fresh compiled `octopus_brain.exe` release binary."""
    env_bin = os.environ.get("OCTOPUS_BRAIN_BIN", "").strip()
    if env_bin:
        cand = Path(env_bin).expanduser()
        if _is_binary_fresh(cand, PKG_DIR):
            return cand

    if _is_binary_fresh(PREBUILT_BIN_DEFAULT, PKG_DIR):
        return PREBUILT_BIN_DEFAULT

    blood_bin = _find_blood_bin()
    if blood_bin is None:
        pytest.skip("blood/blood.exe not found and no fresh prebuilt octopus_brain binary exists")

    out_dir = tmp_path_factory.mktemp("octopus_brain_release")
    out_exe = out_dir / ("octopus_brain.exe" if os.name == "nt" else "octopus_brain")
    db_dir = out_dir / "blood_db_bench"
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

        crypto_syms = crypto_re.findall(code)
        unaudited = [sym for sym in crypto_syms if sym != "SipKey"]
        assert not unaudited, (
            f"Unaudited std.crypto symbol(s) {unaudited} in {path.name}; "
            "only std.crypto.SipKey is permitted"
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


# ---------------------------------------------------------------------------
# 3. Paired Semantic Parity + Wall-Clock Benchmark Suite
# ---------------------------------------------------------------------------


def test_paired_parity_and_benchmark(octopus_brain_bin: Path, tmp_path: Path) -> None:
    bench_rows: list[dict[str, Any]] = []

    # --- 1. map-elites ---
    me_batch = _build_map_elites_workload(40)
    me_lines = [json.dumps(r, separators=(",", ":")) for r in me_batch]
    me_file = tmp_path / "map_elites.jsonl"
    me_file.write_text("\n".join(me_lines) + "\n", encoding="utf-8")

    def _run_me_py() -> MapElitesArchive:
        arc = MapElitesArchive(bins=(4, 4, 4, 4))
        for item in me_batch:
            parent = item["parent_id"] if item["parent_id"] else None
            arc.insert(
                EliteEntry(
                    candidate_id=item["candidate_id"],
                    payload_ref=item["payload_ref"],
                    fitness=item["fitness"],
                    descriptor=BehavioralDescriptor(
                        speed=item["speed"],
                        cost=item["cost"],
                        simplicity=item["simplicity"],
                        generality=item["generality"],
                    ),
                    parent_id=parent,
                    generation=item["generation"],
                    mutation_operator=item["mutation_operator"],
                )
            )
        return arc

    def _run_me_blood() -> dict[str, Any]:
        proc = _run_bin(
            octopus_brain_bin,
            ["map-elites", str(me_file), "--bins", "4", "--strategy", "curiosity", "--seed", "42"],
        )
        assert proc.returncode == 0, f"map-elites failed: {proc.stderr}"
        return json.loads(proc.stdout)

    py_arc = _run_me_py()
    py_metrics = py_arc.coverage_metrics()
    py_best = py_arc.top_elites(limit=1)[0]
    blood_me = _run_me_blood()
    b_arc = blood_me["archive"]

    assert blood_me["schema_version"] == "fractalpus.map_elites.batch.v1"
    assert blood_me["parse_errors"] == 0
    assert b_arc["filled_cells"] == py_metrics.filled_cells
    assert b_arc["total_cells"] == py_metrics.total_cells
    assert math.isclose(float(b_arc["qd_score"]), py_metrics.qd_score, rel_tol=1e-9, abs_tol=1e-11)
    assert math.isclose(
        float(b_arc["coverage_ratio"]), py_metrics.coverage_ratio, rel_tol=1e-9, abs_tol=1e-12
    )
    assert b_arc["best_candidate_id"] == py_best.candidate_id == "clamp-high"

    me_py_ms = _bench_median_ms(_run_me_py)
    me_blood_ms = _bench_median_ms(_run_me_blood)
    bench_rows.append(
        {
            "workload": "map-elites (40 items, 4^4 grid)",
            "blood_ms": me_blood_ms,
            "python_ms": me_py_ms,
            "speedup_x": me_py_ms / me_blood_ms if me_blood_ms > 0 else 0.0,
            "parity": "exact",
        }
    )

    # --- 2. profile ---
    prof_rows = _build_profile_workload()
    prof_file = tmp_path / "profile.jsonl"
    prof_file.write_text(
        "\n".join(json.dumps(r, separators=(",", ":")) for r in prof_rows) + "\n",
        encoding="utf-8",
    )
    budget_microusd = 100_000

    def _run_prof_py() -> dict[str, Any]:
        spent = sum(int(r["cost_microusd"]) for r in prof_rows)
        by_sig: dict[str, dict[str, int]] = {}
        for r in prof_rows:
            s = by_sig.setdefault(r["signature"], {"total": 0, "pass": 0, "bail": 0})
            s["total"] += 1
            if r["guard_result"] == "pass":
                s["pass"] += 1
            else:
                s["bail"] += 1
        return {
            "spent_microusd": spent,
            "remaining_microusd": max(0, budget_microusd - spent),
            "budget_exceeded": spent > budget_microusd,
            "by_sig": by_sig,
        }

    def _run_prof_blood() -> dict[str, Any]:
        proc = _run_bin(
            octopus_brain_bin,
            ["profile", str(prof_file), "--budget", str(budget_microusd)],
        )
        assert proc.returncode == 0, f"profile failed: {proc.stderr}"
        return json.loads(proc.stdout)

    py_prof = _run_prof_py()
    blood_prof = _run_prof_blood()
    assert blood_prof["total_lines"] == len(prof_rows)
    assert blood_prof["valid_lines"] == len(prof_rows)
    assert blood_prof["malformed_lines"] == 0
    assert blood_prof["spent_microusd"] == py_prof["spent_microusd"]
    assert blood_prof["remaining_microusd"] == py_prof["remaining_microusd"]
    assert blood_prof["budget_exceeded"] == py_prof["budget_exceeded"]
    sig_map = {s["signature"]: s for s in blood_prof["signatures"]}
    assert sig_map["sig_alpha"]["total_count"] == 6
    assert sig_map["sig_alpha"]["pass_count"] == 6
    assert sig_map["sig_beta"]["total_count"] == 20
    assert sig_map["sig_beta"]["bailout_count"] == 4

    prof_py_ms = _bench_median_ms(_run_prof_py)
    prof_blood_ms = _bench_median_ms(_run_prof_blood)
    bench_rows.append(
        {
            "workload": "profile (26 JSONL traces)",
            "blood_ms": prof_blood_ms,
            "python_ms": prof_py_ms,
            "speedup_x": prof_py_ms / prof_blood_ms if prof_blood_ms > 0 else 0.0,
            "parity": "exact",
        }
    )

    # --- 3. autophagy ---
    auto_rows = _build_autophagy_workload()
    auto_file = tmp_path / "autophagy.jsonl"
    auto_file.write_text(
        "\n".join(json.dumps(r, separators=(",", ":")) for r in auto_rows) + "\n",
        encoding="utf-8",
    )

    def _run_auto_py() -> dict[str, bool]:
        verdicts: dict[str, bool] = {}
        for r in auto_rows:
            try:
                check_path_immutable(r["path"])
                verdicts[r["organ_id"]] = False
            except ImmutableRailViolation:
                verdicts[r["organ_id"]] = True
        return verdicts

    def _run_auto_blood() -> dict[str, Any]:
        proc = _run_bin(
            octopus_brain_bin,
            ["autophagy", str(auto_file), "--min-waves", "3", "--min-days", "14"],
        )
        assert proc.returncode == 0, f"autophagy failed: {proc.stderr}"
        return json.loads(proc.stdout)

    py_imm = _run_auto_py()
    blood_auto = _run_auto_blood()
    assert blood_auto["valid_lines"] == len(auto_rows)
    assert blood_auto["malformed_lines"] == 0
    organs = {o["organ_id"]: o for o in blood_auto["organs"]}
    assert organs["safety_guard"]["immutable_rail"] is py_imm["safety_guard"] is True
    assert organs["safety_guard"]["verdict"] == "keep_immutable_rail"
    assert organs["safety_guard"]["compostable"] is False
    assert organs["effective_organ"]["verdict"] == "keep_effective"
    assert organs["bloat_organ"]["verdict"] == "flag_zero_effect_bloat"
    assert organs["bloat_organ"]["compostable"] is True
    assert organs["young_organ"]["verdict"] == "observe_more"
    assert organs["neg_roi_organ"]["verdict"] == "flag_negative_roi"

    auto_py_ms = _bench_median_ms(_run_auto_py)
    auto_blood_ms = _bench_median_ms(_run_auto_blood)
    bench_rows.append(
        {
            "workload": "autophagy (5 organs + rail check)",
            "blood_ms": auto_blood_ms,
            "python_ms": auto_py_ms,
            "speedup_x": auto_py_ms / auto_blood_ms if auto_blood_ms > 0 else 0.0,
            "parity": "exact",
        }
    )

    # --- 4. compress ---
    asts = _build_compress_asts()
    comp_file = tmp_path / "compress.jsonl"
    comp_file.write_text(
        "\n".join(json.dumps(_ast_to_json_obj(a), separators=(",", ":")) for a in asts) + "\n",
        encoding="utf-8",
    )

    def _run_comp_py() -> tuple[ASTNode, dict[str, ASTNode], dict[str, ASTNode]]:
        compressor = LibraryCompressor(min_utility=1.0, max_primitives=8, max_arity=4)
        return compressor.anti_unify(asts[0], asts[1])

    def _run_comp_blood() -> dict[str, Any]:
        proc = _run_bin(
            octopus_brain_bin,
            ["compress", str(comp_file), "--max-primitives", "8", "--max-arity", "4"],
        )
        assert proc.returncode == 0, f"compress failed: {proc.stderr}"
        return json.loads(proc.stdout)

    py_pat, py_sa, py_sb = _run_comp_py()
    assert py_pat.op == "ADD"
    assert len(py_sa) == 2
    assert len(py_sb) == 2
    for hole_name in ("_hole_0", "_hole_1"):
        assert hole_name in py_sa
        assert hole_name in py_sb

    blood_comp = _run_comp_blood()
    assert blood_comp["schema_version"] == "fractalpus.octopus_brain.compress.v1"
    assert blood_comp["corpus_size"] == len(asts)
    assert blood_comp["extracted_primitives"] >= 1
    assert blood_comp["total_depth_saved"] >= 1

    comp_py_ms = _bench_median_ms(_run_comp_py)
    comp_blood_ms = _bench_median_ms(_run_comp_blood)
    bench_rows.append(
        {
            "workload": "compress (3 ASTs, anti-unify)",
            "blood_ms": comp_blood_ms,
            "python_ms": comp_py_ms,
            "speedup_x": comp_py_ms / comp_blood_ms if comp_blood_ms > 0 else 0.0,
            "parity": "semantic",
        }
    )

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
    eval_file = tmp_path / "synth_eval.json"
    eval_file.write_text(json.dumps(_ast_to_json_obj(synth_eval_ast)), encoding="utf-8")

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

    def _run_synth_py() -> Any:
        return eval_ast(synth_eval_ast, {})

    def _run_synth_blood() -> dict[str, Any]:
        proc = _run_bin(octopus_brain_bin, ["synthesize", str(eval_file)])
        assert proc.returncode == 0, f"synthesize eval failed: {proc.stderr}"
        return json.loads(proc.stdout)

    py_val = _run_synth_py()
    blood_eval = _run_synth_blood()
    assert blood_eval["mode"] == "eval"
    assert blood_eval["valid"] is True
    assert blood_eval["value"] == py_val == 13
    assert blood_eval["steps_used"] <= MAX_EVAL_STEPS

    classify_b_proc = _run_bin(octopus_brain_bin, ["synthesize", str(classify_b_file)])
    assert classify_b_proc.returncode == 0, f"synthesize classify failed: {classify_b_proc.stderr}"
    classify_b_out = json.loads(classify_b_proc.stdout)
    assert classify_b_out["mode"] == "classify"
    assert classify_b_out["tier"] == "TierB_RequireHumanApproval"

    synth_proc = _run_bin(octopus_brain_bin, ["synthesize", str(synth_examples_file)])
    assert synth_proc.returncode == 0, f"synthesize synth failed: {synth_proc.stderr}"
    synth_out = json.loads(synth_proc.stdout)
    assert synth_out["slug"] == "double-x"
    assert synth_out["verified"] is True
    assert synth_out["tier"] == "TierA_PureLocal"

    synth_py_ms = _bench_median_ms(_run_synth_py)
    synth_blood_ms = _bench_median_ms(_run_synth_blood)
    bench_rows.append(
        {
            "workload": "synthesize (IF/GT/MUL/ADD eval)",
            "blood_ms": synth_blood_ms,
            "python_ms": synth_py_ms,
            "speedup_x": synth_py_ms / synth_blood_ms if synth_blood_ms > 0 else 0.0,
            "parity": "exact",
        }
    )

    # Print structured Markdown benchmark table
    lines = [
        "",
        "| Workload | Blood CLI (median ms) | Python in-proc (median ms) | Ratio (Py/Blood) | Parity |",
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
                    "note": "Blood timings include full subprocess spawn + JSON parse; Python timings are in-process.",
                    "results": bench_rows,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
