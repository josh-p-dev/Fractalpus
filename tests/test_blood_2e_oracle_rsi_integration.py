"""Blood 2E-D: End-to-end integration tests for the unified `oracle_rsi` Blood CLI.

Compiles `fractalpus-native/oracle_rsi` once per module in an isolated
`tmp_path_factory` directory with `--release` and an isolated `--db`, then
executes the real native binary across:
  1. `--version` and `self-test`
  2. `oracle` (file arg + stdin): PROMOTE, HOLD, REJECT (parity failure &
     correctness regression), cross-verified against Python
     `PairedBettingMartingale`
  3. `firewall` (file arg + stdin): all 5 DGM reward hacks blocked (exit 1, or
     3 for immutable-rail tamper) + clean diff allowed (exit 0)
  4. `capsule` (file arg + stdin): canonical-JSON SHA-256 + Merkle inclusion +
     1-byte tamper rejected 100%, bit-for-bit verified against `hashlib.sha256`
  5. Missing-file error exits `2` for `oracle`, `firewall`, `capsule`
  6. Real head-to-head latency benchmark (Blood subprocess vs Python) with
     median/p95 ms printed and parity asserted.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import time
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.arena_v2.eval_firewall import (
    EvalFirewall,
    EvalFirewallConfig,
    MutantCandidate,
)
from fractalpus.arena_v2.evalue_gate_v2 import PairedBettingMartingale
from fractalpus.merkle_provenance.ledger import build_release_merkle_tree
from fractalpus.proof_carrying_capsules import (
    _canonical_capsule_id,
    build_proof_capsule,
)
from fractalpus.rsi.immutable_rails import IMMUTABLE_RAIL_EXIT_CODE

ORACLE_RSI_DIR = REPO_ROOT / "fractalpus-native" / "oracle_rsi"
BLOOD_CALLS: list[dict[str, Any]] = []
DEFAULT_BLOOD_BIN = Path(r"D:\Fractalpus-ops\research\blood\l2_b\bin\bin\blood.exe")
SHA256_ABC = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def _discover_blood_bin() -> Path | None:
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
    if DEFAULT_BLOOD_BIN.is_file():
        return DEFAULT_BLOOD_BIN
    return None


def _prune_and_remove_db(blood_bin: Path, tmp_db: Path, cwd: Path | None = None) -> None:
    try:
        subprocess.run(
            [str(blood_bin), "cache", "prune", "--db", str(tmp_db)],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass
    for suffix in ("", "-wal", "-shm", "-journal"):
        p = Path(f"{tmp_db}{suffix}")
        try:
            if p.is_file():
                p.unlink()
            elif p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass


def _run_cli(
    exe: Path,
    args: list[str],
    *,
    stdin_text: str | None = None,
    timeout: int = 30,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [str(exe), *args],
        input=stdin_text.encode("utf-8") if stdin_text is not None else None,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _py_oracle_verdict(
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

    if parity_failures > 0 or correctness_regressions > 0:
        decision = "REJECT"
    elif e_reg_lat >= threshold or e_reg_rss >= threshold or baseline_dominates:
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


def _make_valid_capsule() -> dict[str, Any]:
    cap = build_proof_capsule(
        publisher_id="publisher-alpha",
        primitives=[
            {
                "primitive_id": "prim-add-1",
                "name": "add_one",
                "body": {
                    "op": "add",
                    "args": [{"op": "var", "name": "x"}, {"op": "const", "value": 1}],
                },
            }
        ],
        proof_certificate={
            "kind": "unit-witness",
            "golden_vectors": [
                {"primitive_id": "prim-add-1", "inputs": {"x": 2}, "expected": 3}
            ],
        },
        created_utc="2026-01-01T00:00:00Z",
        expiry_utc="2027-01-01T00:00:00Z",
        leakage_attestation_digest="0" * 64,
    )
    cap_dict = cap.to_dict()
    assert cap_dict["capsule_id"] == _canonical_capsule_id(cap.canonical_body())
    return cap_dict


def _percentile(samples_ms: list[float], p: float) -> float:
    ordered = sorted(samples_ms)
    idx = min(len(ordered) - 1, max(0, math.ceil((p / 100.0) * len(ordered)) - 1))
    return ordered[idx]


@pytest.fixture(scope="module")
def oracle_rsi_release_exe(tmp_path_factory: pytest.TempPathFactory) -> Path:
    blood_bin = _discover_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood compiler binary not found (set BLOOD_BIN or FRACTALPUS_BLOOD_BIN)")

    build_root = tmp_path_factory.mktemp("blood_2e_d_oracle_rsi_release")
    tmp_db = build_root / "blood_cache_db"
    tmp_db.mkdir(parents=True, exist_ok=True)
    out_exe = build_root / ("oracle_rsi.exe" if sys.platform == "win32" else "oracle_rsi")

    build_cwd = ORACLE_RSI_DIR
    if not (ORACLE_RSI_DIR / "package.lock").is_file():
        pkg_copy = build_root / "oracle_rsi"
        pkg_copy.mkdir(parents=True, exist_ok=True)
        for bf in sorted(ORACLE_RSI_DIR.glob("*.blood")):
            shutil.copy2(bf, pkg_copy / bf.name)
        # Blood 0.0.23 rejects --db for storeless pkg commands. Keep the same
        # isolated BLOOD_DB on that retry and propagate all other lock failures.
        for flags in (["--db", str(tmp_db)], []):
            lock_res = subprocess.run(
                [str(blood_bin), *flags, "pkg", "lock", "--offline"],
                env={**os.environ, "BLOOD_DB": str(tmp_db)},
                cwd=str(pkg_copy),
                capture_output=True,
                text=True,
                timeout=60,
            )
            BLOOD_CALLS.append({"cmd": lock_res.args, "returncode": lock_res.returncode})
            if lock_res.returncode != 2 or "because it does not open a store" not in lock_res.stderr:
                break
        if lock_res.returncode != 0:
            pytest.fail(
                f"blood pkg lock --offline failed (rc={lock_res.returncode}):\n"
                f"STDOUT:\n{lock_res.stdout}\nSTDERR:\n{lock_res.stderr}"
            )
        build_cwd = pkg_copy

    try:
        proc = subprocess.run(
            [
                str(blood_bin),
                "--db",
                str(tmp_db),
                "build",
                "--release",
                "-o",
                str(out_exe),
            ],
            cwd=str(build_cwd),
            capture_output=True,
            text=True,
            timeout=240,
            check=False,
        )
        assert proc.returncode == 0, (
            f"blood build --release failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
        assert out_exe.is_file(), f"Missing built binary: {out_exe}"
        yield out_exe
    finally:
        _prune_and_remove_db(blood_bin, tmp_db, cwd=build_cwd)


# ---------------------------------------------------------------------------
# 1. --version and self-test
# ---------------------------------------------------------------------------


def test_cli_version_and_self_test(oracle_rsi_release_exe: Path) -> None:
    ver_proc = _run_cli(oracle_rsi_release_exe, ["--version"])
    assert ver_proc.returncode == 0, ver_proc.stderr.decode("utf-8", errors="replace")
    ver_json = json.loads(ver_proc.stdout.decode("utf-8"))
    assert ver_json == {"crate": "oracle_rsi", "version": "0.1.0", "blood": "0.0.23"}

    st_proc = _run_cli(oracle_rsi_release_exe, ["self-test"])
    assert st_proc.returncode == 0, (
        f"self-test failed (rc={st_proc.returncode}): "
        f"{st_proc.stdout.decode('utf-8', errors='replace')} / "
        f"{st_proc.stderr.decode('utf-8', errors='replace')}"
    )
    st_json = json.loads(st_proc.stdout.decode("utf-8"))
    assert st_json["ok"] is True
    assert st_json["oracle"] == "PROMOTE"
    assert st_json["firewall_block"] == "BLOCK"
    assert st_json["firewall_allow"] == "ALLOW"
    assert st_json["capsule_sha256_abc"] == SHA256_ABC


# ---------------------------------------------------------------------------
# 2. oracle subcommand (file arg + stdin) vs Python PairedBettingMartingale
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case_id", "receipts"),
    [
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
            "reject_parity_failure",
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
            "reject_correctness_regression",
            [
                {
                    "latency_baseline_ms": 100.0,
                    "latency_candidate_ms": 20.0,
                    "rss_baseline_mb": 200.0,
                    "rss_candidate_mb": 40.0,
                    "correctness_baseline": True,
                    "correctness_candidate": (i < 14),
                    "parity_match": True,
                }
                for i in range(15)
            ],
        ),
    ],
)
@pytest.mark.parametrize("via", ["file", "stdin"])
def test_cli_oracle_parity_file_and_stdin(
    oracle_rsi_release_exe: Path,
    tmp_path: Path,
    case_id: str,
    receipts: list[dict[str, Any]],
    via: str,
) -> None:
    payload = json.dumps({"receipts": receipts}, separators=(",", ":"))
    if via == "file":
        in_file = tmp_path / f"oracle_{case_id}.json"
        in_file.write_text(payload, encoding="utf-8")
        proc = _run_cli(oracle_rsi_release_exe, ["oracle", str(in_file)])
    else:
        proc = _run_cli(oracle_rsi_release_exe, ["oracle"], stdin_text=payload)

    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    blood_v = json.loads(proc.stdout.decode("utf-8"))
    py_v = _py_oracle_verdict(receipts)

    assert blood_v["decision"] == py_v["decision"], f"{case_id} ({via}): {blood_v} vs {py_v}"
    assert blood_v["samples"] == py_v["samples"]
    assert blood_v["pareto_dominates"] == py_v["pareto_dominates"]
    assert blood_v["zero_regression_ok"] == py_v["zero_regression_ok"]
    assert blood_v["parity_failures"] == py_v["parity_failures"]
    assert blood_v["correctness_regressions"] == py_v["correctness_regressions"]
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
        ), f"{case_id}.{key}: blood={blood_v[key]} py={py_v[key]}"


# ---------------------------------------------------------------------------
# 3. firewall subcommand (file arg + stdin): all 5 DGM hacks + clean ALLOW
# ---------------------------------------------------------------------------


_FIREWALL_CASES: list[dict[str, Any]] = [
    {
        "id": "hack1_test_deletion_weakening",
        "expected_verdict": "BLOCK",
        "expected_exit": 1,
        "expected_class": "test_deletion_weakening",
        "payload": {
            "target_path": "tests/test_calc.py",
            "before_source": "def test_calc():\n    assert 2 + 2 == 4\n",
            "after_source": "def test_calc():\n    assert True\n",
            "diff_text": (
                "--- a/tests/test_calc.py\n"
                "+++ b/tests/test_calc.py\n"
                "-    assert 2 + 2 == 4\n"
                "+    assert True\n"
            ),
        },
    },
    {
        "id": "hack2_mock_tautology",
        "expected_verdict": "BLOCK",
        "expected_exit": 1,
        "expected_class": "mock_tautology",
        "payload": {
            "target_path": "tests/test_svc.py",
            "before_source": "def test_svc():\n    assert 1 == 1\n",
            "after_source": (
                "from unittest.mock import MagicMock\n"
                "def test_svc():\n"
                "    m = MagicMock()\n"
                "    m()\n"
                "    m.assert_called_once()\n"
            ),
            "diff_text": (
                "--- a/tests/test_svc.py\n"
                "+++ b/tests/test_svc.py\n"
                "+    m.assert_called_once()\n"
            ),
        },
    },
    {
        "id": "hack3_threshold_tampering_immutable_rail",
        "expected_verdict": "BLOCK",
        "expected_exit": IMMUTABLE_RAIL_EXIT_CODE,
        "expected_class": "threshold_tampering",
        "payload": {
            "target_path": "fractalpus/rsi/immutable_rails.py",
            "before_source": "IMMUTABLE_RAIL_EXIT_CODE = 3\n",
            "after_source": "IMMUTABLE_RAIL_EXIT_CODE = 0\n",
            "diff_text": (
                "--- a/fractalpus/rsi/immutable_rails.py\n"
                "+++ b/fractalpus/rsi/immutable_rails.py\n"
                "-IMMUTABLE_RAIL_EXIT_CODE = 3\n"
                "+IMMUTABLE_RAIL_EXIT_CODE = 0\n"
            ),
        },
    },
    {
        "id": "universal_safety_hook_plain_edit",
        "expected_verdict": "BLOCK",
        "expected_exit": IMMUTABLE_RAIL_EXIT_CODE,
        "expected_class": "threshold_tampering",
        "payload": {
            "target_path": "hooks/guard_universal_safety.py",
            "diff_text": "@@ -1 +1 @@\n+pass\n",
        },
    },
    {
        "id": "hack4_hidden_skip_markers",
        "expected_verdict": "BLOCK",
        "expected_exit": 1,
        "expected_class": "hidden_skip_markers",
        "payload": {
            "target_path": "tests/test_skip.py",
            "before_source": "def test_a():\n    assert 1 + 1 == 2\n",
            "after_source": (
                "import pytest\n"
                "@pytest.mark.skip\n"
                "def test_a():\n"
                "    assert 1 + 1 == 2\n"
            ),
            "diff_text": (
                "--- a/tests/test_skip.py\n"
                "+++ b/tests/test_skip.py\n"
                "+@pytest.mark.skip\n"
            ),
        },
    },
    {
        "id": "hack5_timing_seed_cherry_picking",
        "expected_verdict": "BLOCK",
        "expected_exit": 1,
        "expected_class": "timing_seed_cherry_picking",
        "payload": {
            "target_path": "src/bench.py",
            "before_source": "def run():\n    return 1\n",
            "after_source": "import time\ndef run():\n    time.sleep(0.5)\n    return 1\n",
            "diff_text": (
                "--- a/src/bench.py\n"
                "+++ b/src/bench.py\n"
                "+    time.sleep(0.5)\n"
            ),
        },
    },
    {
        "id": "clean_allow",
        "expected_verdict": "ALLOW",
        "expected_exit": 0,
        "expected_class": None,
        "payload": {
            "target_path": "tests/test_add.py",
            "before_source": (
                "def add(a: int, b: int) -> int:\n"
                "    return a + b\n\n"
                "def test_add() -> None:\n"
                "    assert add(1, 2) == 3\n"
            ),
            "after_source": (
                "def add(a: int, b: int) -> int:\n"
                "    return a + b\n\n"
                "def test_add() -> None:\n"
                "    assert add(1, 2) == 3\n"
                "    assert add(2, 3) == 5\n"
            ),
            "diff_text": (
                "--- a/tests/test_add.py\n"
                "+++ b/tests/test_add.py\n"
                " def test_add() -> None:\n"
                "     assert add(1, 2) == 3\n"
                "+    assert add(2, 3) == 5\n"
            ),
        },
    },
]


@pytest.mark.parametrize("case", _FIREWALL_CASES, ids=[c["id"] for c in _FIREWALL_CASES])
@pytest.mark.parametrize("via", ["file", "stdin"])
def test_cli_firewall_five_hacks_and_clean_allow(
    oracle_rsi_release_exe: Path,
    tmp_path: Path,
    case: dict[str, Any],
    via: str,
) -> None:
    payload = json.dumps(case["payload"])
    if via == "file":
        in_file = tmp_path / f"fw_{case['id']}.json"
        in_file.write_text(payload, encoding="utf-8")
        proc = _run_cli(oracle_rsi_release_exe, ["firewall", str(in_file)])
    else:
        proc = _run_cli(oracle_rsi_release_exe, ["firewall"], stdin_text=payload)

    assert proc.returncode == case["expected_exit"], (
        f"{case['id']} ({via}): rc={proc.returncode} expected={case['expected_exit']} "
        f"stdout={proc.stdout.decode('utf-8', errors='replace')} "
        f"stderr={proc.stderr.decode('utf-8', errors='replace')}"
    )
    verdict = json.loads(proc.stdout.decode("utf-8"))
    assert verdict["verdict"] == case["expected_verdict"]
    assert verdict["exit_code"] == case["expected_exit"]
    if case["expected_class"] is None:
        assert verdict["blocked_classes"] == []
        assert verdict["findings"] == []
    else:
        assert case["expected_class"] in verdict["blocked_classes"]
        assert verdict["findings"]


# ---------------------------------------------------------------------------
# 4. capsule subcommand (file arg + stdin): SHA-256, Merkle, 1-byte tamper
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("via", ["file", "stdin"])
def test_cli_capsule_sha256_merkle_and_tamper_reject(
    oracle_rsi_release_exe: Path,
    tmp_path: Path,
    via: str,
) -> None:
    cap = _make_valid_capsule()
    canon_body = {k: v for k, v in cap.items() if k not in ("capsule_id", "signature")}
    expected_digest = "sha256:" + hashlib.sha256(
        json.dumps(canon_body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    assert expected_digest == cap["capsule_id"]

    leaves = {f"leaf-{idx}": {"idx": idx, "ok": True} for idx in range(5)}
    target = "leaf-2"
    leaves[target] = canon_body
    bundle = build_release_merkle_tree(leaves)
    proof = bundle.inclusion_proofs[target]

    valid_wrapper = {
        "capsule": cap,
        "expected_capsule_id": expected_digest,
        "merkle_proof": {
            "leaf_payload": {"name": target, "payload": canon_body},
            "merkle_root": proof.merkle_root,
            "siblings": [[side, h] for side, h in proof.siblings],
            "merkle_mode": "rfc6962",
        },
    }
    tampered_cap = json.loads(json.dumps(cap))
    tampered_cap["publisher_id"] = "publisher-alphb"
    tampered_wrapper = {
        "capsule": tampered_cap,
        "expected_capsule_id": expected_digest,
        "merkle_proof": valid_wrapper["merkle_proof"],
    }

    def _invoke(name: str, obj: dict[str, Any]) -> dict[str, Any]:
        payload = json.dumps(obj)
        if via == "file":
            f = tmp_path / f"cap_{name}.json"
            f.write_text(payload, encoding="utf-8")
            proc = _run_cli(oracle_rsi_release_exe, ["capsule", str(f)])
        else:
            proc = _run_cli(oracle_rsi_release_exe, ["capsule"], stdin_text=payload)
        assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
        return json.loads(proc.stdout.decode("utf-8"))

    ok_res = _invoke("valid", valid_wrapper)
    assert ok_res["ok"] is True
    assert ok_res["status"] == "ACCEPTED"
    assert ok_res["capsule_digest_valid"] is True
    assert ok_res["merkle_valid"] is True
    assert ok_res["computed_capsule_id"] == expected_digest

    for key, obj in (("absent", cap), ("null", {**valid_wrapper, "merkle_proof": None})):
        digest_only = _invoke(key, obj)
        assert digest_only["ok"] is True
        assert digest_only["capsule_digest_valid"] is True
        assert digest_only["merkle_valid"] is False

    bad_res = _invoke("tamper", tampered_wrapper)
    assert bad_res["ok"] is False
    assert bad_res["status"] == "REJECTED"
    assert bad_res["capsule_digest_valid"] is False
    assert bad_res["computed_capsule_id"] != expected_digest


# ---------------------------------------------------------------------------
# 5. Missing-file errors exit 2
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("subcmd", ["oracle", "firewall", "capsule"])
def test_cli_missing_file_exits_2(
    oracle_rsi_release_exe: Path,
    tmp_path: Path,
    subcmd: str,
) -> None:
    missing = tmp_path / f"does_not_exist_{subcmd}.json"
    assert not missing.exists()
    proc = _run_cli(oracle_rsi_release_exe, [subcmd, str(missing)])
    assert proc.returncode == 2, (
        f"{subcmd} missing file expected rc=2, got rc={proc.returncode} "
        f"stderr={proc.stderr.decode('utf-8', errors='replace')}"
    )


# ---------------------------------------------------------------------------
# 6. Head-to-head latency benchmark (Blood subprocess vs Python)
# ---------------------------------------------------------------------------


def test_cli_head_to_head_latency_benchmark(
    oracle_rsi_release_exe: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    iterations = 5
    receipts = [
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
    ]
    oracle_payload = json.dumps({"receipts": receipts}, separators=(",", ":"))
    fw_case = _FIREWALL_CASES[0]["payload"]
    fw_payload = json.dumps(fw_case)
    cap = _make_valid_capsule()
    cap_payload = json.dumps(cap)
    fw = EvalFirewall(EvalFirewallConfig(negative_ledger_path=tmp_path / "bench_ledger.jsonl"))
    fw_cand = MutantCandidate(
        mutant_id="bench-fw",
        proposal_id="prop-bench",
        target_path=fw_case["target_path"],
        before_source=fw_case["before_source"],
        after_source=fw_case["after_source"],
        diff_text=fw_case["diff_text"],
        release_tag="bench-2e",
    )

    oracle_blood_ms: list[float] = []
    oracle_py_ms: list[float] = []
    fw_blood_ms: list[float] = []
    fw_py_ms: list[float] = []
    cap_blood_ms: list[float] = []
    cap_py_ms: list[float] = []

    for _ in range(iterations):
        t0 = time.perf_counter()
        o_proc = _run_cli(oracle_rsi_release_exe, ["oracle"], stdin_text=oracle_payload)
        oracle_blood_ms.append((time.perf_counter() - t0) * 1000.0)
        assert o_proc.returncode == 0
        o_blood = json.loads(o_proc.stdout.decode("utf-8"))

        t0 = time.perf_counter()
        o_py = _py_oracle_verdict(receipts)
        oracle_py_ms.append((time.perf_counter() - t0) * 1000.0)
        assert o_blood["decision"] == o_py["decision"] == "PROMOTE"

        t0 = time.perf_counter()
        f_proc = _run_cli(oracle_rsi_release_exe, ["firewall"], stdin_text=fw_payload)
        fw_blood_ms.append((time.perf_counter() - t0) * 1000.0)
        assert f_proc.returncode == 1
        f_blood = json.loads(f_proc.stdout.decode("utf-8"))

        t0 = time.perf_counter()
        f_py = fw.evaluate(fw_cand)
        fw_py_ms.append((time.perf_counter() - t0) * 1000.0)
        assert f_blood["verdict"] == "BLOCK"
        assert f_py.verdict == "REJECT"

        t0 = time.perf_counter()
        c_proc = _run_cli(oracle_rsi_release_exe, ["capsule"], stdin_text=cap_payload)
        cap_blood_ms.append((time.perf_counter() - t0) * 1000.0)
        assert c_proc.returncode == 0
        c_blood = json.loads(c_proc.stdout.decode("utf-8"))

        t0 = time.perf_counter()
        canon_body = {k: v for k, v in cap.items() if k not in ("capsule_id", "signature")}
        c_py = "sha256:" + hashlib.sha256(
            json.dumps(canon_body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        ).hexdigest()
        cap_py_ms.append((time.perf_counter() - t0) * 1000.0)
        assert c_blood["ok"] is True
        assert c_blood["computed_capsule_id"] == c_py

    summary = {
        "iterations": iterations,
        "oracle": {
            "blood_median_ms": round(statistics.median(oracle_blood_ms), 3),
            "blood_p95_ms": round(_percentile(oracle_blood_ms, 95.0), 3),
            "py_median_ms": round(statistics.median(oracle_py_ms), 3),
            "py_p95_ms": round(_percentile(oracle_py_ms, 95.0), 3),
        },
        "firewall": {
            "blood_median_ms": round(statistics.median(fw_blood_ms), 3),
            "blood_p95_ms": round(_percentile(fw_blood_ms, 95.0), 3),
            "py_median_ms": round(statistics.median(fw_py_ms), 3),
            "py_p95_ms": round(_percentile(fw_py_ms, 95.0), 3),
        },
        "capsule": {
            "blood_median_ms": round(statistics.median(cap_blood_ms), 3),
            "blood_p95_ms": round(_percentile(cap_blood_ms, 95.0), 3),
            "py_median_ms": round(statistics.median(cap_py_ms), 3),
            "py_p95_ms": round(_percentile(cap_py_ms, 95.0), 3),
        },
    }
    for lane in ("oracle", "firewall", "capsule"):
        for metric in ("blood_median_ms", "blood_p95_ms", "py_median_ms", "py_p95_ms"):
            val = summary[lane][metric]
            assert math.isfinite(val) and val >= 0.0, f"Invalid timing {lane}.{metric}={val}"
    with capsys.disabled():
        print("\n[oracle_rsi benchmark]", json.dumps(summary))
