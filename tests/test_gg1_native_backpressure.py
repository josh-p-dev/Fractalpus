"""GG-1 (#9099): Pure-Blood S0 429/Retry-After Backpressure Pacing Crate (backpressure_s0)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"
CRATE_DIR = NATIVE_ROOT / "backpressure_s0"
U64_MAX = (1 << 64) - 1

INVENTED_CAP_PATTERNS = (
    r"\bHARD_CAP_",
    r"\bMAX_WORKERS\b",
    r"\bMAX_TABS\b",
    r"\bclamp_.*_concurrency\b",
)


def _py_sat_mul_1000(secs: int) -> int:
    limit = U64_MAX // 1000
    return U64_MAX if secs > limit else secs * 1000


def _py_sat_add(a: int, b: int) -> int:
    return U64_MAX if b > U64_MAX - a else a + b


def _py_decay_ewma_ms(prev_ewma_ms: int, sample_ms: int, alpha_num: int, alpha_den: int) -> int:
    if alpha_den == 0 or alpha_num > alpha_den:
        return prev_ewma_ms
    keep_num = alpha_den - alpha_num
    lhs = U64_MAX if (sample_ms > 0 and alpha_num > U64_MAX // sample_ms) else alpha_num * sample_ms
    rhs = (
        U64_MAX
        if (prev_ewma_ms > 0 and keep_num > U64_MAX // prev_ewma_ms)
        else keep_num * prev_ewma_ms
    )
    nxt = _py_sat_add(lhs, rhs) // alpha_den
    if nxt == prev_ewma_ms and sample_ms < prev_ewma_ms and prev_ewma_ms > 0:
        return prev_ewma_ms - 1
    return nxt


def _py_eval_pacing(
    now_ms: int,
    cooldown_until_ms: int,
    retry_after_s: int,
    ewma_latency_ms: int,
) -> dict[str, object]:
    """Reference Python stdlib implementation matching backpressure_s0 bit-for-bit."""
    existing_remaining_ms = cooldown_until_ms - now_ms if cooldown_until_ms > now_ms else 0
    retry_after_ms = _py_sat_mul_1000(retry_after_s)
    cooldown_wait_ms = max(existing_remaining_ms, retry_after_ms)
    next_cooldown_until_ms = _py_sat_add(now_ms, cooldown_wait_ms)
    latency_pace_ms = ewma_latency_ms // 4
    wait_ms = max(cooldown_wait_ms, latency_pace_ms)
    in_cooldown = cooldown_wait_ms > 0
    if in_cooldown:
        state = "cooldown"
    elif latency_pace_ms > 0:
        state = "pacing"
    else:
        state = "ready"
    return {
        "ok": True,
        "engine": "backpressure_s0",
        "now_ms": now_ms,
        "cooldown_until_ms": cooldown_until_ms,
        "retry_after_s": retry_after_s,
        "ewma_latency_ms": ewma_latency_ms,
        "existing_remaining_ms": existing_remaining_ms,
        "retry_after_ms": retry_after_ms,
        "cooldown_wait_ms": cooldown_wait_ms,
        "latency_pace_ms": latency_pace_ms,
        "wait_ms": wait_ms,
        "next_cooldown_until_ms": next_cooldown_until_ms,
        "in_cooldown": in_cooldown,
        "state": state,
    }


def _locate_blood() -> str | None:
    locator = NATIVE_ROOT / "toolchain" / "blood_locator.py"
    if not locator.exists():
        return None
    proc = subprocess.run(
        ["python", "-B", str(locator), "--tool", "blood"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    candidate = proc.stdout.strip()
    if proc.returncode == 0 and candidate and Path(candidate).exists():
        return candidate
    return None


def test_crate_layout_and_registration() -> None:
    discovered = {
        p.relative_to(CRATE_DIR).as_posix()
        for p in CRATE_DIR.rglob("*")
        if p.is_file()
    }
    assert "package.blood" in discovered
    assert "src/main.blood" in discovered
    assert "src/backpressure.blood" in discovered
    assert any(rel.startswith("tests/") and rel.endswith(".blood") for rel in discovered)

    workspace = (NATIVE_ROOT / "workspace.blood").read_text(encoding="utf-8")
    assert '"backpressure_s0"' in workspace

    cli_pkg = (NATIVE_ROOT / "cli" / "package.blood").read_text(encoding="utf-8")
    assert 'name: "backpressure_s0"' in cli_pkg
    assert 'path: "../backpressure_s0"' in cli_pkg

    health = (NATIVE_ROOT / "cli" / "health.blood").read_text(encoding="utf-8")
    assert '"backpressure_s0"' in health
    assert "pub fn smoke_backpressure_s0()" in health
    assert "backpressure_s0.eval_pacing(" in health
    # Non-test invocation inside health_json and self_test_json
    assert health.count("smoke_backpressure_s0()") >= 2

    cli_tests = (NATIVE_ROOT / "cli" / "cli_tests.blood").read_text(encoding="utf-8")
    assert "backpressure_s0" in cli_tests
    assert "smoke_backpressure_s0()" in cli_tests


def test_distinct_from_backoff_window_and_zero_invented_caps() -> None:
    src = (CRATE_DIR / "src" / "backpressure.blood").read_text(encoding="utf-8")
    main_src = (CRATE_DIR / "src" / "main.blood").read_text(encoding="utf-8")
    combined_code = "\n".join(
        line
        for line in (src + "\n" + main_src).splitlines()
        if not line.lstrip().startswith("//")
    )

    assert "namespace backpressure_s0" in src
    assert "pub fn eval_pacing(" in src
    assert "pub fn decay_ewma_ms(" in src
    assert "std.Unsafe" not in combined_code
    for pattern in INVENTED_CAP_PATTERNS:
        assert re.search(pattern, combined_code) is None, f"forbidden pattern {pattern}"


def test_pacing_reference_math_exact_and_decay() -> None:
    idle = _py_eval_pacing(5000, 0, 0, 0)
    assert idle["wait_ms"] == 0
    assert idle["in_cooldown"] is False
    assert idle["state"] == "ready"

    ra = _py_eval_pacing(1000, 0, 5, 400)
    assert ra["retry_after_ms"] == 5000
    assert ra["wait_ms"] == 5000
    assert ra["next_cooldown_until_ms"] == 6000
    assert ra["in_cooldown"] is True
    assert ra["state"] == "cooldown"

    cd = _py_eval_pacing(2000, 9500, 3, 0)
    assert cd["existing_remaining_ms"] == 7500
    assert cd["wait_ms"] == 7500
    assert cd["next_cooldown_until_ms"] == 9500

    # Smooth decay back to 0ms on healthy responses
    ewma = 800
    prev_wait = _py_eval_pacing(10000, 9500, 0, ewma)["wait_ms"]
    assert prev_wait == 200
    steps = 0
    while ewma > 0 and steps < 100:
        nxt = _py_decay_ewma_ms(ewma, 0, 1, 4)
        assert nxt < ewma
        cur = _py_eval_pacing(10000 + steps, 9500, 0, nxt)
        assert cur["wait_ms"] <= prev_wait
        assert cur["in_cooldown"] is False
        prev_wait = cur["wait_ms"]
        ewma = nxt
        steps += 1
    assert ewma == 0
    assert prev_wait == 0

    extreme = _py_eval_pacing(1000, 0, U64_MAX, 0)
    assert extreme["retry_after_ms"] == U64_MAX
    assert extreme["wait_ms"] == U64_MAX
    assert extreme["next_cooldown_until_ms"] == U64_MAX


def test_blood_native_check_and_test() -> None:
    blood = _locate_blood()
    if blood is None:
        pytest.skip("blood toolchain not installed locally")

    with tempfile.TemporaryDirectory(prefix="blood_iso_gg1_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        iso_db = str(tmp_path / "db")
        isolated_crate = tmp_path / "backpressure_s0"
        shutil.copytree(
            CRATE_DIR,
            isolated_crate,
            ignore=shutil.ignore_patterns(".blood", "target", "*.exe", "*.pdb"),
        )
        env = dict(os.environ)
        check = subprocess.run(
            [blood, "--db", iso_db, "check"],
            cwd=str(isolated_crate),
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
            check=False,
        )
        assert check.returncode == 0, f"blood check failed:\n{check.stdout}\n{check.stderr}"

        lint = subprocess.run(
            [blood, "--db", iso_db, "lint"],
            cwd=str(isolated_crate),
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
            check=False,
        )
        assert lint.returncode == 0, f"blood lint failed:\n{lint.stdout}\n{lint.stderr}"

        tests = subprocess.run(
            [blood, "--db", iso_db, "test"],
            cwd=str(isolated_crate),
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
            check=False,
        )
        assert tests.returncode == 0, f"blood test failed:\n{tests.stdout}\n{tests.stderr}"
