"""Unmocked real-subprocess tests for the Native vs Python Pareto Oracle."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import random
import subprocess
import sys
from typing import Any

from fractalpus.arena.native_adapters import (
    GateThresholds,
    GenericNativeAdapter,
    ParityVector,
    discover_native_adapters,
    get_native_adapter,
)
from fractalpus.arena.native_pareto_oracle import (
    EvalConfig,
    NativeParetoOracle,
    PairedSubprocessHarness,
    _parse_gnu_time_maxrss_mb,
    _parse_trampoline_metrics,
    attest_native_pareto_verdict,
    record_on_leaderboard,
    verify_native_pareto_verdict,
)
from fractalpus.arena_v2.signed_leaderboard import SignedParetoLeaderboard

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_worker_script(
    path: Path,
    *,
    sleep_s: float = 0.0,
    alloc_mb: int = 0,
    flip_vector_id: str | None = None,
) -> Path:
    """Write a real standalone Python script for paired subprocess testing."""
    code = (
        "import json, sys, time\n"
        f"sleep_s = {sleep_s!r}\n"
        f"alloc_mb = {alloc_mb!r}\n"
        f"flip_id = {flip_vector_id!r}\n"
        "raw = sys.stdin.read().strip()\n"
        "data = json.loads(raw) if raw else {}\n"
        "vid = str(data.get('vector_id', ''))\n"
        "buf = None\n"
        "if alloc_mb > 0:\n"
        "    size = alloc_mb * 1024 * 1024\n"
        "    buf = bytearray(size)\n"
        "    for idx in range(0, size, 4096):\n"
        "        buf[idx] = 1\n"
        "if sleep_s > 0:\n"
        "    time.sleep(sleep_s)\n"
        "decision = 'deny' if (flip_id and vid == flip_id) else 'allow'\n"
        "print(json.dumps({'decision': decision, 'vector_id': vid}, sort_keys=True))\n"
    )
    path.write_text(code, encoding="utf-8", newline="\n")
    return path


def _make_vectors(count: int) -> list[ParityVector]:
    return [
        ParityVector(
            vector_id=f"vec_{idx:02d}",
            stdin_bytes=json.dumps({"vector_id": f"vec_{idx:02d}"}).encode("utf-8"),
        )
        for idx in range(count)
    ]


def _make_script_adapter(
    name: str,
    baseline_script: Path,
    vectors: list[ParityVector],
    *,
    candidate_no_site: bool = False,
    baseline_no_site: bool = False,
) -> GenericNativeAdapter:
    base_flags = ["-S", "-B"] if baseline_no_site else ["-B"]
    cand_flags = ["-S", "-B"] if candidate_no_site else ["-B"]
    return GenericNativeAdapter(
        name=name,
        vectors=vectors,
        baseline_cmd_builder=lambda _r, _w, _v: [sys.executable, *base_flags, str(baseline_script)],
        candidate_cmd_builder=lambda exe, _w, _v: [sys.executable, *cand_flags, str(exe)],
        thresholds=GateThresholds(warmup_runs=1, measured_runs=1),
    )


def _dynamic_tag(major: int, minor: int, patch: int) -> str:
    return f"v{major}.{minor}.{patch}"


def test_real_paired_promote_attest_and_leaderboard(tmp_path: Path) -> None:
    """Real heavier baseline vs lean fast candidate -> PROMOTE, attest, and record."""
    baseline = _write_worker_script(tmp_path / "baseline.py", sleep_s=0.12, alloc_mb=28)
    candidate = _write_worker_script(tmp_path / "candidate.py", sleep_s=0.0, alloc_mb=0)
    adapter = _make_script_adapter(
        "synth_promote", baseline, _make_vectors(25), candidate_no_site=True
    )
    config = EvalConfig(
        repo_root=REPO_ROOT,
        candidate_exe=candidate,
        release_tag=_dynamic_tag(1, 0, 0),
        commit_sha="a" * 40,
        warmup_runs=1,
        measured_runs=1,
    )
    verdict = NativeParetoOracle().evaluate(adapter, config)

    assert verdict.verdict == "PROMOTE", f"reasons={verdict.reasons} e={verdict.e_value} gate={verdict.gate_decision}"
    assert verdict.pareto_dominates is True
    assert verdict.retirement_authorized is True
    assert verdict.parity.exact_match is True
    assert verdict.parity.passed == verdict.parity.total >= 25
    assert verdict.e_value >= 20.0
    assert verdict.evalue_gate_verdict["decision"] == "PROMOTE"
    assert verdict.python_profile.peak_ram_mb is not None
    assert verdict.native_profile.peak_ram_mb is not None
    assert verdict.python_profile.peak_ram_mb > 0.0
    assert verdict.native_profile.peak_ram_mb > 0.0
    assert verdict.native_profile.peak_ram_mb < verdict.python_profile.peak_ram_mb
    assert verdict.speedup_p50 > 1.0

    signing_key = "test-oracle-signing-key-promote"
    attested = attest_native_pareto_verdict(verdict, signing_key)
    verify_res = verify_native_pareto_verdict(attested.to_dict(), signing_key)
    assert verify_res["ok"] is True

    board = SignedParetoLeaderboard(tmp_path / "leaderboard.jsonl")
    entry, report = record_on_leaderboard(attested, board, signing_key=signing_key)
    assert entry is not None
    assert report["approved"] is True
    assert report["evalue_decision"] == "PROMOTE"
    assert board.verify_chain(signing_key=signing_key).valid is True


def test_fail_closed_single_vector_parity_drop_reject(tmp_path: Path) -> None:
    """Faster candidate with 24/25 parity (vec_12 flipped) must REJECT and AUTO_REVERT."""
    baseline = _write_worker_script(tmp_path / "base_drop.py", sleep_s=0.05)
    candidate = _write_worker_script(
        tmp_path / "cand_drop.py", sleep_s=0.0, flip_vector_id="vec_12"
    )
    adapter = _make_script_adapter(
        "synth_parity_drop", baseline, _make_vectors(25), candidate_no_site=True
    )
    config = EvalConfig(
        repo_root=REPO_ROOT,
        candidate_exe=candidate,
        release_tag=_dynamic_tag(1, 0, 1),
        commit_sha="b" * 40,
        warmup_runs=0,
        measured_runs=1,
    )
    verdict = NativeParetoOracle().evaluate(adapter, config)

    assert verdict.verdict == "REJECT"
    assert verdict.pareto_dominates is False
    assert verdict.retirement_authorized is False
    assert verdict.parity.exact_match is False
    assert verdict.parity.passed == 24
    assert verdict.parity.total == 25
    assert verdict.evalue_gate_verdict["decision"] == "AUTO_REVERT"
    assert len(verdict.parity.failed_vectors) == 1
    assert verdict.parity.failed_vectors[0]["vector_id"] == "vec_12"

    board = SignedParetoLeaderboard(tmp_path / "leaderboard_reject.jsonl")
    entry, report = record_on_leaderboard(verdict, board)
    assert entry is None
    assert report["approved"] is False


def _run_regression_case(
    tmp_path: Path,
    name: str,
    patch: int,
    *,
    cand_sleep_s: float = 0.0,
    cand_alloc_mb: int = 0,
) -> Any:
    baseline = _write_worker_script(tmp_path / f"{name}_base.py", sleep_s=0.0, alloc_mb=0)
    candidate = _write_worker_script(
        tmp_path / f"{name}_cand.py", sleep_s=cand_sleep_s, alloc_mb=cand_alloc_mb
    )
    adapter = _make_script_adapter(
        name, baseline, _make_vectors(15), baseline_no_site=True, candidate_no_site=True
    )
    config = EvalConfig(
        repo_root=REPO_ROOT,
        candidate_exe=candidate,
        release_tag=_dynamic_tag(1, 0, patch),
        warmup_runs=0,
        measured_runs=1,
    )
    return NativeParetoOracle().evaluate(adapter, config)


def test_latency_regression_reject(tmp_path: Path) -> None:
    """100% parity candidate slower than baseline (40ms vs 0ms) must REJECT."""
    verdict = _run_regression_case(tmp_path, "synth_lat_reg", 2, cand_sleep_s=0.040)
    assert verdict.parity.exact_match is True
    assert verdict.verdict == "REJECT"
    assert verdict.pareto_dominates is False
    assert verdict.retirement_authorized is False


def test_ram_regression_reject(tmp_path: Path) -> None:
    """100% parity candidate using 32MB extra RAM must REJECT."""
    verdict = _run_regression_case(tmp_path, "synth_ram_reg", 3, cand_alloc_mb=32)
    assert verdict.parity.exact_match is True
    assert verdict.verdict == "REJECT"
    assert verdict.pareto_dominates is False
    assert verdict.retirement_authorized is False


def test_tamper_and_nonce_replay_rejection(tmp_path: Path) -> None:
    """Fresh attestation verifies; replay, 1-byte tamper, and wrong key all fail."""
    baseline = _write_worker_script(tmp_path / "base_att.py", sleep_s=0.005)
    candidate = _write_worker_script(tmp_path / "cand_att.py", sleep_s=0.0)
    adapter = _make_script_adapter("synth_attest", baseline, _make_vectors(3))
    config = EvalConfig(
        repo_root=REPO_ROOT,
        candidate_exe=candidate,
        release_tag=_dynamic_tag(1, 0, 4),
        warmup_runs=0,
        measured_runs=1,
    )
    verdict = NativeParetoOracle().evaluate(adapter, config)
    signing_key = "primary-signing-key-001"
    attested_dict = attest_native_pareto_verdict(verdict, signing_key).to_dict()

    seen_nonces: set[str] = set()
    fresh = verify_native_pareto_verdict(attested_dict, signing_key, seen_nonces=seen_nonces)
    assert fresh["ok"] is True

    replay = verify_native_pareto_verdict(attested_dict, signing_key, seen_nonces=seen_nonces)
    assert replay["ok"] is False

    tampered = copy.deepcopy(attested_dict)
    tampered["verdict"] = "PROMOTE" if tampered["verdict"] != "PROMOTE" else "REJECT"
    tamper_res = verify_native_pareto_verdict(tampered, signing_key)
    assert tamper_res["ok"] is False

    wrong_key = verify_native_pareto_verdict(attested_dict, "wrong-signing-key-999")
    assert wrong_key["ok"] is False


def _select_hooks_subset(vectors: list[ParityVector]) -> list[ParityVector]:
    by_id = {v.vector_id: v for v in vectors}
    wanted = [
        "contract_malformed_json",
        "contract_codex_deny",
        "contract_codex_allow",
        "contract_empty_stdin",
    ]
    subset = [by_id[vid] for vid in wanted if vid in by_id]
    first_deny = next((v for v in vectors if v.expected_decision == "deny" and v.category == "bucket_a"), None)
    first_allow = next((v for v in vectors if v.expected_decision == "allow" and v.category == "bucket_a"), None)
    if first_deny is not None:
        subset.append(first_deny)
    if first_allow is not None:
        subset.append(first_allow)
    return subset


def _write_prototype_a_hook(path: Path) -> Path:
    code = (
        "import json, sys\n"
        "raw = sys.stdin.read()\n"
        "if 'push --force' in raw or 'bad json' in raw:\n"
        "    print(json.dumps({'decision': 'block'}))\n"
        "    raise SystemExit(2)\n"
        "print(json.dumps({'decision': 'allow'}))\n"
    )
    path.write_text(code, encoding="utf-8", newline="\n")
    return path


def _write_conformant_hook_wrapper(path: Path, real_hook: Path) -> Path:
    code = (
        "import subprocess, sys\n"
        f"hook = {str(real_hook)!r}\n"
        "proc = subprocess.run([sys.executable, '-B', hook], input=sys.stdin.buffer.read())\n"
        "raise SystemExit(proc.returncode)\n"
    )
    path.write_text(code, encoding="utf-8", newline="\n")
    return path


def test_hooks_bucket_a_and_prototype_a_fail_closed(tmp_path: Path) -> None:
    """Hooks adapter exposes >=128 vectors; Prototype-A fails closed; wrapper matches."""
    hooks_adapter = get_native_adapter("hooks")
    all_vectors = list(hooks_adapter.load_vectors(REPO_ROOT))
    assert len(all_vectors) >= 128

    subset = _select_hooks_subset(all_vectors)
    subset_adapter = GenericNativeAdapter(
        name="hooks_subset",
        vectors=subset,
        baseline_cmd_builder=hooks_adapter.build_baseline_cmd,
        candidate_cmd_builder=hooks_adapter.build_candidate_cmd,
        normalizer=hooks_adapter.normalize,
        workdir_preparer=hooks_adapter.prepare_workdir,
        thresholds=GateThresholds(warmup_runs=0, measured_runs=1),
    )
    proto_a = _write_prototype_a_hook(tmp_path / "proto_a_hook.py")
    proto_verdict = NativeParetoOracle().evaluate(
        subset_adapter,
        EvalConfig(repo_root=REPO_ROOT, candidate_exe=proto_a, warmup_runs=0, measured_runs=1),
    )
    assert proto_verdict.verdict == "REJECT"
    assert proto_verdict.retirement_authorized is False
    assert proto_verdict.parity.exact_match is False

    wrapper = _write_conformant_hook_wrapper(
        tmp_path / "conformant_hook.py", REPO_ROOT / "hooks" / "guard_universal_safety.py"
    )
    ok_verdict = NativeParetoOracle().evaluate(
        subset_adapter,
        EvalConfig(repo_root=REPO_ROOT, candidate_exe=wrapper, warmup_runs=0, measured_runs=1),
    )
    assert ok_verdict.parity.exact_match is True


def test_status_comms_and_autopilot_real_fixtures(tmp_path: Path) -> None:
    """Real baseline subprocesses for status_comms and autopilot normalize cleanly."""
    harness = PairedSubprocessHarness()
    for adapter_name, min_count in (("status_comms", 4), ("autopilot", 5)):
        adapter = get_native_adapter(adapter_name)
        vectors = list(adapter.load_vectors(REPO_ROOT))
        assert len(vectors) >= min_count
        for vec in vectors:
            workdir = tmp_path / adapter_name / vec.vector_id
            workdir.mkdir(parents=True, exist_ok=True)
            adapter.prepare_workdir(workdir, vec, REPO_ROOT)
            cmd = adapter.build_baseline_cmd(REPO_ROOT, workdir, vec)
            res = harness.run_once(cmd, cwd=workdir, stdin_bytes=vec.stdin_bytes, timeout_s=vec.timeout_s)
            outcome = adapter.normalize(res.exit_code, res.stdout, res.stderr, vec, workdir)
            assert outcome.ok is True, f"{adapter_name}/{vec.vector_id}: {outcome.error}"
            if vec.vector_id == "status_corrupt_mission":
                assert res.exit_code == 1


def test_cellular_adapter_auto_discovery(tmp_path: Path) -> None:
    """External package_dir discovers @register_native_adapter without polluting global."""
    synth_file = tmp_path / "synth_adapter.py"
    synth_file.write_text(
        "from fractalpus.arena.native_adapters import GenericNativeAdapter, register_native_adapter\n"
        "@register_native_adapter\n"
        "def make_synth_demo():\n"
        "    return GenericNativeAdapter(name='synth_demo')\n",
        encoding="utf-8",
        newline="\n",
    )
    discovered = discover_native_adapters(package_dir=tmp_path)
    assert "synth_demo" in discovered

    global_adapters = discover_native_adapters()
    assert "hooks" in global_adapters
    assert "status_comms" in global_adapters
    assert "autopilot" in global_adapters
    assert "synth_demo" not in global_adapters


def _write_4d_pareto_worker(path: Path) -> Path:
    code = (
        "import json, sys\n"
        "vec = json.loads(sys.stdin.read())\n"
        "q, lat, cost, par = vec['quality'], vec['latency_ms'], vec['cost_usd'], vec['parallelism']\n"
        "nq = max(0.0, min(1.0, q))\n"
        "nl = 1.0 / (1.0 + max(0.0, lat) / 100.0)\n"
        "nc = 1.0 / (1.0 + max(0.0, cost) * 10.0)\n"
        "np_ = max(0.0, par) / (1.0 + max(0.0, par))\n"
        "hv = nq * nl * nc * np_\n"
        "dom = (q >= 0.8) and (lat <= 50.0) and (cost <= 0.1) and (par >= 2.0)\n"
        "print(json.dumps({'hv': hv, 'dominates_ref': dom}, sort_keys=True))\n"
    )
    path.write_text(code, encoding="utf-8", newline="\n")
    return path


def test_skeptic_differential_4d_pareto_f3_blood_01(tmp_path: Path) -> None:
    """50 deterministic 4D Pareto vectors match within 1e-12 across paired subprocesses."""
    rng = random.Random(20261226)
    py_worker = _write_4d_pareto_worker(tmp_path / "py_4d.py")
    cand_worker = _write_4d_pareto_worker(tmp_path / "cand_4d.py")
    vectors: list[ParityVector] = []
    for idx in range(50):
        payload = {
            "quality": rng.uniform(0.5, 1.0),
            "latency_ms": rng.uniform(1.0, 200.0),
            "cost_usd": rng.uniform(0.0, 0.5),
            "parallelism": rng.uniform(1.0, 16.0),
        }
        vectors.append(
            ParityVector(
                vector_id=f"pareto4d_{idx:02d}",
                stdin_bytes=json.dumps(payload, sort_keys=True).encode("utf-8"),
            )
        )

    adapter = _make_script_adapter(
        "pareto_4d_diff", py_worker, vectors, baseline_no_site=True, candidate_no_site=True
    )
    harness = PairedSubprocessHarness()
    config = EvalConfig(repo_root=REPO_ROOT, candidate_exe=cand_worker, warmup_runs=0, measured_runs=1)
    samples = [harness.run_paired_trial(adapter, vec, config, idx) for idx, vec in enumerate(vectors)]

    for sample in samples:
        assert sample.parity_ok is True
        py_data = json.loads(sample.python_verdict.replace("'", '"').replace("True", "true").replace("False", "false"))
        cand_data = json.loads(sample.native_verdict.replace("'", '"').replace("True", "true").replace("False", "false"))
        assert abs(float(py_data["hv"]) - float(cand_data["hv"])) <= 1e-12

    verdict = NativeParetoOracle(harness=harness).score_samples(
        "pareto_4d_diff", samples, GateThresholds(warmup_runs=0, measured_runs=1)
    )
    assert verdict.parity.exact_match is True


def test_cli_end_to_end_subprocess_json(tmp_path: Path) -> None:
    """CLI module invocation emits valid JSON verdict with receipt_sha256."""
    wrapper = _write_conformant_hook_wrapper(
        tmp_path / "cli_hook_cand.py", REPO_ROOT / "hooks" / "guard_universal_safety.py"
    )
    clean_env = dict(os.environ)
    clean_env.pop("PYTHONPATH", None)
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.arena.native_pareto_oracle",
            "--subsystem",
            "hooks",
            "--candidate",
            str(wrapper),
            "--repo-root",
            str(REPO_ROOT),
            "--limit",
            "4",
            "--warmup-runs",
            "0",
            "--measured-runs",
            "1",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        env=clean_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    payload: dict[str, Any] = json.loads(proc.stdout)
    assert payload["subsystem"] == "hooks"
    assert isinstance(payload["receipt_sha256"], str)
    assert len(payload["receipt_sha256"]) >= 64
    assert all(ch in "0123456789abcdef" for ch in payload["receipt_sha256"])
    assert payload["parity"]["total"] == 4


def test_parse_gnu_time_maxrss_mb_clean_nonzero_and_malformed() -> None:
    """GNU time -o parser handles clean, non-zero-exit, and malformed outputs."""
    clean = _parse_gnu_time_maxrss_mb("FRACTALPUS_MAXRSS_KIB=14320\n")
    assert clean is not None
    assert abs(clean - (14320.0 / 1024.0)) < 1e-9

    nonzero = _parse_gnu_time_maxrss_mb(
        "Command exited with non-zero status 2\nFRACTALPUS_MAXRSS_KIB=14320\n"
    )
    assert nonzero is not None
    assert abs(nonzero - (14320.0 / 1024.0)) < 1e-9

    for bad in (
        "",
        "Command exited with non-zero status 1\n",
        "FRACTALPUS_MAXRSS_KIB=0\n",
        "FRACTALPUS_MAXRSS_KIB=-512\n",
        "FRACTALPUS_MAXRSS_KIB=not_a_number\n",
        "FRACTALPUS_MAXRSS_KIB=nan\n",
    ):
        assert _parse_gnu_time_maxrss_mb(bad) is None


def test_parse_trampoline_metrics_valid_and_corrupt() -> None:
    """Linux wait4 trampoline JSON parser extracts wall_ms/peak_ram_mb safely."""
    wall_ms, peak_ram_mb = _parse_trampoline_metrics(
        json.dumps({"wall_ms": 4.25, "maxrss_kib": 12288})
    )
    assert wall_ms == 4.25
    assert peak_ram_mb == 12.0

    for corrupt in (
        "",
        "{not valid json",
        "[]",
        json.dumps({"wall_ms": "bad", "maxrss_kib": 0}),
        json.dumps({"wall_ms": -1.0, "maxrss_kib": -100}),
        json.dumps({"wall_ms": True, "maxrss_kib": False}),
    ):
        assert _parse_trampoline_metrics(corrupt) == (None, None)
