"""Blood 2E-A: End-to-end verification suite for native Blood oracle_rsi e-value oracle.

Covers:
1. Dynamic Blood toolchain discovery.
2. Static hazard guard verification across `fractalpus-native/oracle_rsi/*.blood`
   and `package.blood` (zero std.Unsafe, mandatory std.SecureMap, zero unseeded
   Map/Set/OrderedMap/Map.new, zero bsqlite/std.crypto/pkg/tls, no .Db cap).
3. Real Blood CLI gate tests (`check`, `lint`, `test`) using an isolated tmp_path DB.
4. Live cross-verification of Blood ONS e-value math & PROMOTE/HOLD/REJECT verdicts
   against Python `fractalpus.arena_v2.evalue_gate_v2.PairedBettingMartingale`.
"""
from __future__ import annotations

from itertools import product
import json
import math
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
from typing import Any

import pytest

from fractalpus.arena_v2.evalue_gate_v2 import (
    PairedBettingMartingale,
    _OneSidedONSMartingale,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
ORACLE_RSI_DIR = REPO_ROOT / "fractalpus-native" / "oracle_rsi"

_EXE_SUFFIX = ".exe" if os.name == "nt" else ""
_BLOOD_EXE_NAME = f"blood{_EXE_SUFFIX}"

_DB_CAP_RE = re.compile(r"\.\bDb\b")
_BSQLITE_RE = re.compile(r"\bbsqlite\b")
_UNSAFE_RE = re.compile(r"\bstd\.Unsafe\b")
_TLS_OR_CRYPTO_RE = re.compile(r"(?:pkg/tls|\bstd\.crypto\b)")
_SECURE_MAP_RE = re.compile(r"\b(?:std\.)?SecureMap\b")
_UNSEEDED_MAP_RE = re.compile(
    r"\b(?:std\.Map|std\.Set|std\.OrderedMap|Map\.new)\b"
)

BLOOD_CALLS: list[dict[str, Any]] = []


def _candidate_blood_paths(base_dir: Path) -> list[Path]:
    candidates = [base_dir / _BLOOD_EXE_NAME]
    if _EXE_SUFFIX:
        candidates.append(base_dir / "blood")
    return candidates


def _first_existing_file(candidates: list[Path]) -> Path | None:
    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def _ops_config_candidates(repo_root: Path) -> list[Path]:
    configs: list[Path] = [repo_root / ".ops" / "fractalpus.json"]
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            common_raw = Path(proc.stdout.strip())
            common_dir = (
                common_raw if common_raw.is_absolute() else (repo_root / common_raw)
            ).resolve()
            common_cfg = common_dir.parent / ".ops" / "fractalpus.json"
            if common_cfg not in configs:
                configs.append(common_cfg)
    except (OSError, subprocess.SubprocessError):
        pass
    return configs


def discover_blood_binary(repo_root: Path | None = None) -> Path | None:
    """Dynamically locate the Blood compiler binary."""
    for env_key in ("BLOOD_BIN", "FRACTALPUS_BLOOD_BIN"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            cand = Path(raw).expanduser()
            if cand.is_file():
                return cand

    which_hit = shutil.which("blood")
    if which_hit:
        cand = Path(which_hit)
        if cand.is_file():
            return cand

    # Standard installed ops location
    known_l2b = Path("D:/Fractalpus-ops/research/blood/l2_b/bin/bin") / _BLOOD_EXE_NAME
    if known_l2b.is_file():
        return known_l2b

    root = Path(repo_root).resolve() if repo_root is not None else REPO_ROOT
    for cfg_path in _ops_config_candidates(root):
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        paths_cfg = data.get("paths")
        if not isinstance(paths_cfg, dict):
            continue
        runtime_raw = paths_cfg.get("ops_runtime_dir")
        if not isinstance(runtime_raw, str) or not runtime_raw.strip():
            continue
        bin_dir = (
            Path(runtime_raw.strip()).expanduser()
            / "research"
            / "blood"
            / "l2_b"
            / "bin"
            / "bin"
        )
        found = _first_existing_file(_candidate_blood_paths(bin_dir))
        if found is not None:
            return found

    return None


def _run_blood(
    blood_exe: Path,
    args: list[str],
    *,
    cwd: Path,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    cmd = [str(blood_exe), *args]
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    BLOOD_CALLS.append(
        {
            "cmd": cmd,
            "cwd": str(cwd),
            "returncode": proc.returncode,
        }
    )
    return proc


def _prune_blood_cache(blood_exe: Path, tmp_db: Path) -> None:
    try:
        subprocess.run(
            [str(blood_exe), "--db", str(tmp_db), "cache", "prune"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _strip_line_comments(source: str) -> str:
    out_lines: list[str] = []
    for line in source.splitlines():
        in_str = False
        escaped = False
        buf: list[str] = []
        i = 0
        while i < len(line):
            ch = line[i]
            if in_str:
                buf.append(ch)
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                    buf.append(ch)
                elif ch == "/" and i + 1 < len(line) and line[i + 1] == "/":
                    break
                else:
                    buf.append(ch)
            i += 1
        out_lines.append("".join(buf))
    return "\n".join(out_lines)


def _blood_exe_or_skip() -> Path:
    exe = discover_blood_binary(REPO_ROOT)
    if exe is None:
        pytest.skip("Blood compiler binary not found in environment")
    return exe


# ---------------------------------------------------------------------------
# 1. Static Blood Hazard Guards
# ---------------------------------------------------------------------------


def test_oracle_rsi_static_hazard_guards() -> None:
    assert ORACLE_RSI_DIR.is_dir(), f"Missing directory: {ORACLE_RSI_DIR}"
    pkg_path = ORACLE_RSI_DIR / "package.blood"
    core_path = ORACLE_RSI_DIR / "evalue_oracle.blood"
    tests_path = ORACLE_RSI_DIR / "evalue_oracle_tests.blood"

    assert pkg_path.is_file(), f"Missing {pkg_path}"
    assert core_path.is_file(), f"Missing {core_path}"
    assert tests_path.is_file(), f"Missing {tests_path}"

    blood_files = sorted(ORACLE_RSI_DIR.glob("*.blood"))
    assert len(blood_files) >= 3

    for bf in blood_files:
        raw = bf.read_text(encoding="utf-8")
        code = _strip_line_comments(raw)
        assert not _UNSAFE_RE.search(code), f"Forbidden std.Unsafe in {bf.name}"
        assert not _UNSEEDED_MAP_RE.search(
            code
        ), f"Forbidden unseeded Map/Set/OrderedMap in {bf.name}"
        assert not _BSQLITE_RE.search(code), f"Forbidden bsqlite in {bf.name}"
        assert not _TLS_OR_CRYPTO_RE.search(
            code
        ), f"Forbidden std.crypto or pkg/tls in {bf.name}"

    core_code = _strip_line_comments(core_path.read_text(encoding="utf-8"))
    assert _SECURE_MAP_RE.search(
        core_code
    ), "evalue_oracle.blood must use std.SecureMap"

    pkg_code = _strip_line_comments(pkg_path.read_text(encoding="utf-8"))
    assert not _DB_CAP_RE.search(
        pkg_code
    ), "oracle_rsi package.blood must not declare .Db capability"


# ---------------------------------------------------------------------------
# 2. Real Blood CLI Gate Tests (check, lint, test)
# ---------------------------------------------------------------------------


def _extract_verify_lock_block() -> str:
    lock_src = (
        REPO_ROOT / "fractalpus-native" / "autopilot" / "package.lock"
    ).read_text(encoding="utf-8")
    m = re.search(
        r'(\s*LockedDep\s*\{\s*name:\s*"verify"[\s\S]*?\n\s*\})',
        lock_src,
    )
    assert m is not None, "Could not extract verify LockedDep block from autopilot/package.lock"
    block = m.group(1).lstrip("\r\n")
    return f"Lock {{\n  deps: [\n{block}\n  ]\n}}\n"


def test_oracle_rsi_blood_check_lint_test(tmp_path: Path) -> None:
    blood_exe = _blood_exe_or_skip()
    iso_db = tmp_path / "blood_db"
    iso_db.mkdir(parents=True, exist_ok=True)

    if (ORACLE_RSI_DIR / "package.lock").is_file():
        pkg_dir = ORACLE_RSI_DIR
    else:
        pkg_dir = tmp_path / "oracle_rsi_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        for bf in ORACLE_RSI_DIR.glob("*.blood"):
            shutil.copy2(bf, pkg_dir / bf.name)
        (pkg_dir / "package.lock").write_text(
            _extract_verify_lock_block(), encoding="utf-8"
        )

    try:
        chk = _run_blood(
            blood_exe, ["--db", str(iso_db), "check"], cwd=pkg_dir
        )
        assert chk.returncode == 0, (
            f"blood check failed (rc={chk.returncode}):\n"
            f"STDOUT:\n{chk.stdout}\nSTDERR:\n{chk.stderr}"
        )

        lnt = _run_blood(
            blood_exe, ["--db", str(iso_db), "lint"], cwd=pkg_dir
        )
        assert lnt.returncode == 0, (
            f"blood lint failed (rc={lnt.returncode}):\n"
            f"STDOUT:\n{lnt.stdout}\nSTDERR:\n{lnt.stderr}"
        )
        lint_combined = f"{lnt.stdout}\n{lnt.stderr}"
        assert (
            "0 finding" in lint_combined.lower()
            or "0 lint finding" in lint_combined.lower()
            or "no findings" in lint_combined.lower()
            or lnt.stdout.strip() == ""
            or (
                "warning" not in lint_combined.lower()
                and "error" not in lint_combined.lower()
            )
        ), f"Unexpected blood lint findings:\n{lint_combined}"

        tst = _run_blood(
            blood_exe, ["--db", str(iso_db), "test"], cwd=pkg_dir
        )
        assert tst.returncode == 0, (
            f"blood test failed (rc={tst.returncode}):\n"
            f"STDOUT:\n{tst.stdout}\nSTDERR:\n{tst.stderr}"
        )
    finally:
        _prune_blood_cache(blood_exe, iso_db)


# ---------------------------------------------------------------------------
# 3. Live Cross-Verification: Blood oracle_rsi vs Python evalue_gate_v2
# ---------------------------------------------------------------------------


def _py_reference_verdict(
    receipts: list[dict[str, Any]],
    *,
    threshold: float = 20.0,
    alpha: float = 0.05,
    min_samples: int = 1,
    require_strict_pareto: bool = True,
    require_zero_regression: bool = True,
    eps: float = 1e-9,
) -> dict[str, Any]:
    lat_m = PairedBettingMartingale(direction="lower_is_better")
    rss_m = PairedBettingMartingale(direction="lower_is_better")
    parity_failures = 0
    correctness_regressions = 0
    base_lats: list[float] = []
    cand_lats: list[float] = []
    base_rsss: list[float] = []
    cand_rsss: list[float] = []

    for r in receipts:
        if not bool(r["parity_match"]):
            parity_failures += 1
        if bool(r["correctness_baseline"]) and not bool(r["correctness_candidate"]):
            correctness_regressions += 1
        bl = float(r["latency_baseline_ms"])
        cl = float(r["latency_candidate_ms"])
        br = float(r["rss_baseline_mb"])
        cr = float(r["rss_candidate_mb"])
        lat_m.update(bl, cl)
        rss_m.update(br, cr)
        base_lats.append(bl)
        cand_lats.append(cl)
        base_rsss.append(br)
        cand_rsss.append(cr)

    n = len(receipts)
    if n == 0:
        return {
            "decision": "HOLD",
            "e_value": 1.0,
            "e_value_latency": 1.0,
            "e_value_rss": 1.0,
            "e_regress_latency": 1.0,
            "e_regress_rss": 1.0,
            "pareto_dominates": False,
            "zero_regression_ok": True,
            "parity_failures": 0,
            "correctness_regressions": 0,
            "samples": 0,
        }

    e_lat = lat_m.e_promote
    e_rss = rss_m.e_promote
    combined = statistics.fmean((e_lat, e_rss))
    e_reg_lat = lat_m.e_regress
    e_reg_rss = rss_m.e_regress

    base_lat_mean = statistics.fmean(base_lats)
    cand_lat_mean = statistics.fmean(cand_lats)
    base_rss_mean = statistics.fmean(base_rsss)
    cand_rss_mean = statistics.fmean(cand_rsss)

    base_lat_med = statistics.median(base_lats)
    cand_lat_med = statistics.median(cand_lats)
    base_rss_med = statistics.median(base_rsss)
    cand_rss_med = statistics.median(cand_rsss)

    cand_all_le = (
        cand_lat_med <= base_lat_med + eps
        and cand_lat_mean <= base_lat_mean + eps
        and cand_rss_med <= base_rss_med + eps
        and cand_rss_mean <= base_rss_mean + eps
    )
    cand_any_lt = (
        cand_lat_med < base_lat_med - eps
        or cand_lat_mean < base_lat_mean - eps
        or cand_rss_med < base_rss_med - eps
        or cand_rss_mean < base_rss_mean - eps
    )
    pareto_dom = cand_all_le and cand_any_lt

    base_all_le = (
        base_lat_med <= cand_lat_med + eps
        and base_lat_mean <= cand_lat_mean + eps
        and base_rss_med <= cand_rss_med + eps
        and base_rss_mean <= cand_rss_mean + eps
    )
    any_axis_regressed = (
        cand_lat_med > base_lat_med + eps
        or cand_lat_mean > base_lat_mean + eps
        or cand_rss_med > base_rss_med + eps
        or cand_rss_mean > base_rss_mean + eps
    )
    baseline_dominates = base_all_le and any_axis_regressed

    zero_reg_ok = (
        parity_failures == 0
        and correctness_regressions == 0
        and e_reg_lat < threshold
        and e_reg_rss < threshold
        and not baseline_dominates
        and (not require_zero_regression or not any_axis_regressed)
    )

    if parity_failures > 0:
        decision = "REJECT"
    elif correctness_regressions > 0:
        decision = "REJECT"
    elif e_reg_lat >= threshold or e_reg_rss >= threshold:
        decision = "REJECT"
    elif baseline_dominates:
        decision = "REJECT"
    elif n < min_samples:
        decision = "HOLD"
    elif require_zero_regression and any_axis_regressed:
        decision = "HOLD"
    elif require_strict_pareto and not pareto_dom:
        decision = "HOLD"
    elif combined < max(threshold, 1.0 / alpha):
        decision = "HOLD"
    else:
        decision = "PROMOTE"

    return {
        "decision": decision,
        "e_value": combined,
        "e_value_latency": e_lat,
        "e_value_rss": e_rss,
        "e_regress_latency": e_reg_lat,
        "e_regress_rss": e_reg_rss,
        "pareto_dominates": pareto_dom,
        "zero_regression_ok": zero_reg_ok,
        "parity_failures": parity_failures,
        "correctness_regressions": correctness_regressions,
        "samples": n,
    }


def test_python_reference_ons_golden_math() -> None:
    m = _OneSidedONSMartingale(mu_0=0.0)
    expected = [
        (1.0, 1.25, 0.75),
        (1.375, 1.3822314049586777, 0.75),
        (1.890625, 1.5144628099173554, 0.75),
        (2.599609375, 1.646694214876033, 0.75),
    ]
    for exp_e, exp_a, exp_lam in expected:
        got_e = m.update(0.5)
        assert math.isclose(got_e, exp_e, rel_tol=1e-9)
        assert math.isclose(m._a, exp_a, rel_tol=1e-9)
        assert math.isclose(m._lambda, exp_lam, rel_tol=1e-9)


def test_oracle_rsi_live_python_cross_verification(tmp_path: Path) -> None:
    blood_exe = _blood_exe_or_skip()
    iso_db = tmp_path / "blood_db_xver"
    driver_dir = tmp_path / "oracle_xver_driver"
    iso_db.mkdir(parents=True, exist_ok=True)
    driver_dir.mkdir(parents=True, exist_ok=True)

    cases: list[tuple[str, list[dict[str, Any]]]] = [
        (
            "promote_15",
            [
                {
                    "latency_baseline_ms": 100.0,
                    "latency_candidate_ms": 50.0,
                    "rss_baseline_mb": 200.0,
                    "rss_candidate_mb": 100.0,
                    "correctness_baseline": True,
                    "correctness_candidate": True,
                    "parity_match": True,
                }
                for _ in range(15)
            ],
        ),
        (
            "hold_small_5",
            [
                {
                    "latency_baseline_ms": 100.0,
                    "latency_candidate_ms": 90.0,
                    "rss_baseline_mb": 200.0,
                    "rss_candidate_mb": 180.0,
                    "correctness_baseline": True,
                    "correctness_candidate": True,
                    "parity_match": True,
                }
                for _ in range(5)
            ],
        ),
        (
            "reject_parity",
            [
                {
                    "latency_baseline_ms": 100.0,
                    "latency_candidate_ms": 10.0,
                    "rss_baseline_mb": 200.0,
                    "rss_candidate_mb": 20.0,
                    "correctness_baseline": True,
                    "correctness_candidate": True,
                    "parity_match": (i < 15),
                }
                for i in range(16)
            ],
        ),
        (
            "reject_latency_regression",
            [
                {
                    "latency_baseline_ms": 50.0,
                    "latency_candidate_ms": 100.0,
                    "rss_baseline_mb": 200.0,
                    "rss_candidate_mb": 100.0,
                    "correctness_baseline": True,
                    "correctness_candidate": True,
                    "parity_match": True,
                }
                for _ in range(15)
            ],
        ),
    ]

    # Two independent fair rounds per axis. Taking the larger e-value
    # instead of a fixed mixture would raise the null mean to 1.28125.
    def receipt(lat: int, rss: int) -> dict[str, Any]:
        return {
            "latency_baseline_ms": 1 + lat,
            "latency_candidate_ms": 1 - lat,
            "rss_baseline_mb": 1 + rss,
            "rss_candidate_mb": 1 - rss,
            "correctness_baseline": True,
            "correctness_candidate": True,
            "parity_match": True,
        }

    for i, (a, b, c, d) in enumerate(product((-1, 1), repeat=4)):
        cases.append((f"null_{i}", [receipt(a, b), receipt(c, d)]))

    # With flat RSS the mean crosses 20 at round 8, and 100 at round 11.
    gates = {
        "single_axis": (7, 20.0, 0.05, "HOLD"),
        "default_pass": (8, 20.0, 0.05, "PROMOTE"),
        "strict_alpha": (8, 20.0, 0.01, "HOLD"),
        "strict_threshold": (8, 100.0, 0.05, "HOLD"),
        "strict_pass": (11, 20.0, 0.01, "PROMOTE"),
    }
    for name, (n, _, _, _) in gates.items():
        cases.append((name, [receipt(1, 0)] * n))

    blood_payloads = []
    for name, receipts in cases:
        payload: dict[str, Any] = {"receipts": receipts}
        if name in gates:
            _, threshold, alpha, _ = gates[name]
            payload["config"] = {"evalue_promote_threshold": threshold, "alpha": alpha}
        blood_payloads.append(json.dumps(payload, separators=(",", ":")))

    shutil.copy2(
        ORACLE_RSI_DIR / "evalue_oracle.blood",
        driver_dir / "evalue_oracle.blood",
    )

    pkg_blood = (
        "Package {\n"
        '    name: "oracle_xver_driver"\n'
        '    version: "0.1.0"\n'
        '    entry: "oracle_rsi.main"\n'
        "    caps: [.Env, .Fs, .Stdio, .Random]\n"
        "}\n"
    )

    lines = [
        "namespace oracle_rsi",
        "",
        "pub fn main() -> u8 needs { std.sys.Stdio, std.sys.Random } fails { std.sys.IoError } {",
    ]
    for idx, payload_text in enumerate(blood_payloads):
        escaped = json.dumps(payload_text)
        lines.append(f"    let r{idx} = evaluate_oracle_json({escaped})")
        lines.append(f'    std.sys.Stdio.write_out("$r{idx}\\n")?')
    lines.append("    0u8")
    lines.append("}")
    main_blood = "\n".join(lines) + "\n"

    (driver_dir / "package.blood").write_text(pkg_blood, encoding="utf-8")
    (driver_dir / "main.blood").write_text(main_blood, encoding="utf-8")

    try:
        proc = _run_blood(
            blood_exe, ["--db", str(iso_db), "run"], cwd=driver_dir
        )
        assert proc.returncode == 0, (
            f"blood run failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
        out_lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip().startswith("{")]
        assert len(out_lines) == len(cases), (
            f"Expected {len(cases)} JSON verdict lines, got {len(out_lines)}:\n{proc.stdout}"
        )

        null_values = []
        for (name, receipts), raw_line in zip(cases, out_lines):
            blood_v = json.loads(raw_line)
            if name.startswith("null_"):
                null_values.append(blood_v["e_value"])
            if name in gates:
                _, threshold, alpha, expected = gates[name]
                assert blood_v["decision"] == expected, name
                py_v = _py_reference_verdict(receipts, threshold=threshold, alpha=alpha)
            else:
                py_v = _py_reference_verdict(receipts)

            assert blood_v["decision"] == py_v["decision"], f"{name}: {blood_v} vs {py_v}"
            assert blood_v["samples"] == py_v["samples"], f"{name}: samples mismatch"
            assert blood_v["pareto_dominates"] == py_v["pareto_dominates"], name
            assert blood_v["zero_regression_ok"] == py_v["zero_regression_ok"], name
            assert blood_v["parity_failures"] == py_v["parity_failures"], name
            assert (
                blood_v["correctness_regressions"] == py_v["correctness_regressions"]
            ), name
            for key in (
                "e_value",
                "e_value_latency",
                "e_value_rss",
                "e_regress_latency",
                "e_regress_rss",
            ):
                assert math.isclose(
                    float(blood_v[key]),
                    float(py_v[key]),
                    rel_tol=1e-6,
                    abs_tol=1e-9,
                ), f"{name}.{key}: blood={blood_v[key]} py={py_v[key]}"
        assert statistics.fmean(null_values) == pytest.approx(1.0, abs=1e-12)
    finally:
        _prune_blood_cache(blood_exe, iso_db)
