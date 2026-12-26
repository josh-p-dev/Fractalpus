"""Behavioral tests for R51-1 C5 Executable Arrival Tablets & Null-Work Gate."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from statistics import median
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from fractalpus.budget.ledger import BudgetLedger, CommitReceipt, ReservationNotFoundError
from fractalpus.epistemic import (
    ArrivalTablet,
    FalsificationDiff,
    TabletSuiteReport,
    default_arrival_tablets,
    probe_custom_runtime,
    run_arrival_tablets,
    run_null_work_probe,
)
from fractalpus.smartscripts._primitives import SkillCondition
from fractalpus.smartscripts.compiler import SmartScriptManifest, SmartScriptStep
from fractalpus.smartscripts.runtime import SmartScriptRuntime, _is_noop_command

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_sealed_live_skill(
    store_dir: Path,
    skill_id: str,
    argv: list[str],
    *,
    avg_tokens_used: int = 200,
) -> Path:
    sdir = store_dir / skill_id
    sdir.mkdir(parents=True, exist_ok=True)
    script_src = "def run(inputs):\n    return {'ok': True}\n"
    (sdir / "v1_script.py").write_text(script_src, encoding="utf-8")
    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=f"wf_{skill_id}",
        version=1,
        steps=[
            SmartScriptStep(
                step_index=0,
                step_kind="shell",
                modality="cli",
                action="run_python",
                params={"argv": argv},
                avg_tokens_used=avg_tokens_used,
            )
        ],
        provenance="live_execution",
        enabled=True,
        script_filename="v1_script.py",
        script_sha256=hashlib.sha256(script_src.encode("utf-8")).hexdigest(),
    )
    manifest.manifest_sha256 = manifest.compute_sha256()
    manifest.save(sdir / "v1.manifest.json")
    (sdir / "active.json").write_text(
        json.dumps(
            {
                "skill_id": skill_id,
                "active_version": 1,
                "versions": [1],
                "health_state": "healthy",
                "consecutive_failures": 0,
            }
        ),
        encoding="utf-8",
    )
    return sdir


# ---------------------------------------------------------------------------
# 1. All 6 C5 Arrival Tablets: positive, negative, expiry, telemetry, speed
# ---------------------------------------------------------------------------


def test_arrival_tablets_repo_hot_path_confirmed_and_fast() -> None:
    report = run_arrival_tablets(REPO_ROOT)
    assert isinstance(report, TabletSuiteReport)
    assert report.checked == 6
    assert report.verdict == "CONFIRMED", report.to_dict()
    assert report.confirmed == 6
    assert report.falsified == 0
    assert report.blocked_p0 == 0
    assert report.expired == 0
    assert report.total_elapsed_ms > 0.0
    elapsed = []
    for _ in range(30):
        start = time.perf_counter_ns()
        warm = run_arrival_tablets(REPO_ROOT)
        elapsed.append((time.perf_counter_ns() - start) / 1e6)
        assert warm.confirmed == warm.checked == 6
    assert median(elapsed) < 5.0


def test_no_confirmation_without_current_coverage(tmp_path: Path) -> None:
    expired = run_arrival_tablets(REPO_ROOT, now_utc=datetime(2099, 1, 1, tzinfo=timezone.utc))
    assert expired.expired == expired.checked == 6
    assert expired.confirmed == 0
    assert expired.verdict == "BLOCKED_P0"
    for ids in ([], ["unknown"], ["T-P0-NULL-WORK-DRY-RUN", "unknown"]):
        assert run_arrival_tablets(REPO_ROOT, tablet_ids=ids).verdict == "BLOCKED_P0"
    assert run_arrival_tablets(tmp_path).verdict == "BLOCKED_P0"
    assert run_arrival_tablets(REPO_ROOT, target_paths=[]).verdict == "BLOCKED_P0"


@pytest.mark.parametrize("target", ["missingxyz.py", "../outside.py", "absolute"])
def test_tablet_cli_rejects_missing_or_external_files(tmp_path: Path, target: str) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("pass\n", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.epistemic.arrival_tablets",
         "--repo-root", str(repo), "--files", str(outside) if target == "absolute" else target,
         "--json"],
        capture_output=True, text=True, cwd=REPO_ROOT,
    )
    assert proc.returncode == 2, proc.stderr
    assert json.loads(proc.stdout)["verdict"] == "BLOCKED_P0"


@pytest.mark.parametrize("invalid", [-8, float("nan"), float("inf"), -float("inf")])
def test_invalid_telemetry_resets_before_increment(tmp_path: Path, invalid: float) -> None:
    key = "T-P0-NULL-WORK-DRY-RUN"
    stats = tmp_path / "stats.json"
    stats.write_text(json.dumps({key: {"firing_count": invalid, "prevented_count": invalid}}))
    result = run_arrival_tablets(REPO_ROOT, tablet_ids=[key], stats_path=stats)
    assert result.verdict == "CONFIRMED"
    assert json.loads(stats.read_text())[key] == {"firing_count": 1, "prevented_count": 0}


@pytest.mark.parametrize(("tablet", "source"), [
    ("T-P0-NULL-WORK-DRY-RUN", "tokens_saved_est = max(\n    1, 0)\n"),
    ("T-P0-NULL-WORK-DRY-RUN", "if dry_run: receipt.tokens_saved_est = 99\n"),
    ("T-P0-NULL-WORK-DRY-RUN", "return Receipt(execution_mode='dry_run', tokens_saved_est=99)\n"),
    ("T-P0-MCP-PATH-TRAVERSAL", "# TODO reject ..\n    return root / skill_id\n"),
])
def test_tablet_checks_executable_code_after_warmup(tmp_path: Path, tablet: str, source: str) -> None:
    path = tmp_path / "runtime.py"
    bad = "def run(root, skill_id, dry_run):\n    " + source
    clean = "def run(root, skill_id, dry_run):\n    pass\n"
    path.write_bytes(clean.ljust(len(bad)).encode())
    assert run_arrival_tablets(tmp_path, target_paths=[path], tablet_ids=[tablet]).verdict == "CONFIRMED"
    path.write_bytes(bad.encode())
    result = run_arrival_tablets(tmp_path, target_paths=[path], tablet_ids=[tablet])
    assert result.verdict == "BLOCKED_P0"
    assert result.diffs[0].evidence


def test_tablet_null_work_dry_run_catches_python_and_blood_regressions(tmp_path: Path) -> None:
    bad_py = tmp_path / "runtime.py"
    bad_py.write_text(
        "def _record_receipt(receipt):\n"
        "    if receipt.tokens_saved_est <= 0 and receipt.success:\n"
        "        receipt.tokens_saved_est = max(1, int(receipt.baseline_tokens_saved))\n",
        encoding="utf-8",
    )
    bad_exec = tmp_path / "executor.blood"
    bad_exec.write_text(
        "pub fn exec_step(dry_run: bool) {\n"
        "    tokens_saved += step.avg_tokens_used\n"
        "    if dry_run {\n"
        "        return\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    bad_main = tmp_path / "main.blood"
    bad_main.write_text(
        "priv fn cmd_run() {\n"
        "    let effective: u64 = if res.exit_code == 0 { 1u64 } else { 0u64 }\n"
        "}\n",
        encoding="utf-8",
    )
    rep = run_arrival_tablets(
        tmp_path,
        target_paths=[bad_py, bad_exec, bad_main],
        tablet_ids=["T-P0-NULL-WORK-DRY-RUN"],
    )
    assert rep.verdict == "BLOCKED_P0"
    ev_text = "\n".join(rep.diffs[0].evidence)
    assert "max(1" in ev_text
    assert "unconditional tokens_saved" in ev_text
    assert "!res.dry_run" in ev_text

    # Verify clean dry_run / else-branch Blood code passes cleanly.
    clean_exec = tmp_path / "clean_executor.blood"
    clean_exec.write_text(
        "pub fn exec_step(dry_run: bool) {\n"
        "    if dry_run {\n"
        "        outputs.insert(\"mode\", \"dry_run\")\n"
        "    } else {\n"
        "        tokens_saved += step.avg_tokens_used\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    clean_main = tmp_path / "clean_main.blood"
    clean_main.write_text(
        "priv fn cmd_run() {\n"
        "    let effective: u64 = if !res.dry_run && res.exit_code == 0 { 1u64 } else { 0u64 }\n"
        "}\n",
        encoding="utf-8",
    )
    clean_rep = run_arrival_tablets(
        tmp_path,
        target_paths=[clean_exec, clean_main],
        tablet_ids=["T-P0-NULL-WORK-DRY-RUN"],
    )
    assert clean_rep.verdict == "CONFIRMED", clean_rep.to_dict()


def test_tablet_blood_random_fixed_prod_distinguishes_prod_from_tests(tmp_path: Path) -> None:
    prod_bad = tmp_path / "prod.blood"
    prod_bad.write_text(
        "pub fn init_rng() {\n"
        "    provide { std.sys.Random.Fixed(42) } { run_inner() }\n"
        "}\n",
        encoding="utf-8",
    )
    test_file = tmp_path / "feature_tests.blood"
    test_file.write_text(
        "pub fn test_helper() {\n"
        "    provide { std.sys.Random.Fixed(7) } { check() }\n"
        "}\n",
        encoding="utf-8",
    )
    proof_file = tmp_path / "verify_proofs" / "proof.blood"
    proof_file.parent.mkdir(parents=True)
    proof_file.write_text(
        "pub fn prove() {\n"
        "    provide { std.sys.Random.Fixed(9) } { ok() }\n"
        "}\n",
        encoding="utf-8",
    )
    inline_test = tmp_path / "bench_and_test.blood"
    inline_test.write_text(
        'test "deterministic" {\n'
        "    provide { std.sys.Random.Fixed(1) } { ok() }\n"
        "}\n"
        "priv fn cmd_bench() {\n"
        "    provide { std.sys.Random.Fixed(2) } { ok() }\n"
        "}\n",
        encoding="utf-8",
    )

    rep_bad = run_arrival_tablets(
        tmp_path,
        target_paths=[prod_bad],
        tablet_ids=["T-P0-BLOOD-RANDOM-FIXED-PROD"],
    )
    assert rep_bad.verdict == "BLOCKED_P0"
    assert "std.sys.Random.Fixed" in rep_bad.diffs[0].evidence[0]

    rep_ignored = run_arrival_tablets(
        tmp_path,
        target_paths=[test_file, proof_file, inline_test],
        tablet_ids=["T-P0-BLOOD-RANDOM-FIXED-PROD"],
    )
    assert rep_ignored.verdict == "CONFIRMED", rep_ignored.to_dict()


def test_tablet_blood_unscoped_db_positive_and_negative(tmp_path: Path) -> None:
    bad_script = tmp_path / "run_bad.py"
    bad_script.write_text(
        "import subprocess\n"
        'subprocess.run(["blood", "check", "pkg"])\n',
        encoding="utf-8",
    )
    good_script = tmp_path / "run_good.py"
    good_script.write_text(
        "import subprocess\n"
        'subprocess.run(["blood", "check", "--db", "/tmp/b.db", "pkg"])\n',
        encoding="utf-8",
    )

    rep_bad = run_arrival_tablets(
        tmp_path,
        target_paths=[bad_script],
        tablet_ids=["T-P0-BLOOD-UNSCOPED-DB"],
    )
    assert rep_bad.verdict == "FALSIFIED"
    assert "--db" in rep_bad.diffs[0].evidence[0]

    rep_good = run_arrival_tablets(
        tmp_path,
        target_paths=[good_script],
        tablet_ids=["T-P0-BLOOD-UNSCOPED-DB"],
    )
    assert rep_good.verdict == "CONFIRMED", rep_good.to_dict()


def test_tablet_bash_secret_bypass_catches_reads_and_skips_guard_defs(tmp_path: Path) -> None:
    bad_secret = tmp_path / "leak.py"
    bad_secret.write_text(
        "from pathlib import Path\n"
        'data = Path(".env").read_text()\n'
        'cmd = ["bash", "-c", "cat ~/.aws/credentials"]\n',
        encoding="utf-8",
    )
    guard_def = tmp_path / "guard.py"
    guard_def.write_text(
        '_FORBIDDEN_FILENAMES = {".env", "id_rsa", "credentials.json"}\n'
        'if low.contains(".env"):\n'
        '    raise ValueError("rejected .env")\n',
        encoding="utf-8",
    )

    rep_bad = run_arrival_tablets(
        tmp_path,
        target_paths=[bad_secret],
        tablet_ids=["T-P0-BASH-SECRET-BYPASS"],
    )
    assert rep_bad.verdict == "BLOCKED_P0"
    assert len(rep_bad.diffs[0].evidence) >= 2

    rep_guard = run_arrival_tablets(
        tmp_path,
        target_paths=[guard_def],
        tablet_ids=["T-P0-BASH-SECRET-BYPASS"],
    )
    assert rep_guard.verdict == "CONFIRMED", rep_guard.to_dict()


def test_tablet_mcp_path_traversal_catches_unvalidated_join(tmp_path: Path) -> None:
    bad_resolver = tmp_path / "bad_mcp.py"
    bad_resolver.write_text(
        "def resolve_skill(store_dir, skill_id):\n"
        "    return store_dir / skill_id\n",
        encoding="utf-8",
    )
    good_resolver = tmp_path / "good_mcp.py"
    good_resolver.write_text(
        "def resolve_skill(store_dir, skill_id):\n"
        '    if ".." in skill_id or "/" in skill_id:\n'
        '        raise ValueError("path traversal rejected")\n'
        "    return store_dir / skill_id\n",
        encoding="utf-8",
    )

    rep_bad = run_arrival_tablets(
        tmp_path,
        target_paths=[bad_resolver],
        tablet_ids=["T-P0-MCP-PATH-TRAVERSAL"],
    )
    assert rep_bad.verdict == "BLOCKED_P0"
    assert "store_dir / skill_id" in rep_bad.diffs[0].evidence[0]

    rep_good = run_arrival_tablets(
        tmp_path,
        target_paths=[good_resolver],
        tablet_ids=["T-P0-MCP-PATH-TRAVERSAL"],
    )
    assert rep_good.verdict == "CONFIRMED", rep_good.to_dict()


def test_tablet_missing_repo_fake_credits_catches_violation(tmp_path: Path) -> None:
    bad_preflight = tmp_path / "preflight_bad.py"
    bad_preflight.write_text(
        "def check(repo_dir):\n"
        "    if not repo_dir.is_dir():\n"
        '        emit({"state": "effective", "tokens_saved": 42})\n'
        "        return False\n",
        encoding="utf-8",
    )
    good_preflight = tmp_path / "preflight_good.py"
    good_preflight.write_text(
        "def check(repo_dir):\n"
        "    if not repo_dir.is_dir():\n"
        '        return {"ok": False, "tokens_saved": 0}\n',
        encoding="utf-8",
    )

    rep_bad = run_arrival_tablets(
        tmp_path,
        target_paths=[bad_preflight],
        tablet_ids=["T-P0-MISSING-REPO-FAKE-CREDITS"],
    )
    assert rep_bad.verdict == "BLOCKED_P0"
    assert "effective" in rep_bad.diffs[0].evidence[0]

    rep_good = run_arrival_tablets(
        tmp_path,
        target_paths=[good_preflight],
        tablet_ids=["T-P0-MISSING-REPO-FAKE-CREDITS"],
    )
    assert rep_good.verdict == "CONFIRMED", rep_good.to_dict()


def test_tablet_expiry_and_telemetry_persistence(tmp_path: Path) -> None:
    stats_file = tmp_path / "tablet_stats.json"
    bad_file = tmp_path / "bad.py"
    bad_file.write_text(
        'subprocess.run(["blood", "test", "pkg"])\n',
        encoding="utf-8",
    )
    now_active = datetime(2026, 6, 1, tzinfo=timezone.utc)
    now_expired = datetime(2099, 1, 1, tzinfo=timezone.utc)

    rep1 = run_arrival_tablets(
        tmp_path,
        target_paths=[bad_file],
        tablet_ids=["T-P0-BLOOD-UNSCOPED-DB"],
        now_utc=now_active,
        stats_path=stats_file,
    )
    assert rep1.verdict == "FALSIFIED"
    assert rep1.diffs[0].expired is False
    assert rep1.diffs[0].firing_count == 1
    assert rep1.diffs[0].prevented_count == 1

    # Second active run increments both counters from persisted JSON.
    rep2 = run_arrival_tablets(
        tmp_path,
        target_paths=[bad_file],
        tablet_ids=["T-P0-BLOOD-UNSCOPED-DB"],
        now_utc=now_active,
        stats_path=stats_file,
    )
    assert rep2.diffs[0].firing_count == 2
    assert rep2.diffs[0].prevented_count == 2

    # Expired run marks expired=True and does not increment firing_count.
    rep3 = run_arrival_tablets(
        tmp_path,
        target_paths=[bad_file],
        tablet_ids=["T-P0-BLOOD-UNSCOPED-DB"],
        now_utc=now_expired,
        stats_path=stats_file,
    )
    assert rep3.expired == 1
    assert rep3.diffs[0].expired is True
    assert rep3.diffs[0].firing_count == 2
    assert rep3.diffs[0].prevented_count == 3

    saved = json.loads(stats_file.read_text(encoding="utf-8"))
    assert saved["T-P0-BLOOD-UNSCOPED-DB"]["firing_count"] == 2
    assert saved["T-P0-BLOOD-UNSCOPED-DB"]["prevented_count"] == 3


def test_default_arrival_tablets_have_required_metadata() -> None:
    tablets = default_arrival_tablets()
    ids = {t.tablet_id for t in tablets}
    expected = {
        "T-P0-NULL-WORK-DRY-RUN",
        "T-P0-BLOOD-RANDOM-FIXED-PROD",
        "T-P0-BLOOD-UNSCOPED-DB",
        "T-P0-BASH-SECRET-BYPASS",
        "T-P0-MCP-PATH-TRAVERSAL",
        "T-P0-MISSING-REPO-FAKE-CREDITS",
    }
    assert ids == expected
    for t in tablets:
        assert isinstance(t, ArrivalTablet)
        assert t.falsifies_assumption.strip()
        assert t.expiry_utc.endswith("Z")


# ---------------------------------------------------------------------------
# 2. Null-Work Counterexample Gate (real runtime + broken runtime injection)
# ---------------------------------------------------------------------------


def test_null_work_probe_confirms_real_smartscript_runtime(tmp_path: Path) -> None:
    diff = run_null_work_probe(work_dir=tmp_path / "nullwork")
    assert isinstance(diff, FalsificationDiff)
    assert diff.verdict == "CONFIRMED", diff.to_dict()
    assert diff.evidence == []
    assert diff.elapsed_ms > 0.0
    assert diff.prevented_count == 0
    for name in ("wrapped_noop", "skipped_baseline", "dry_run_missing"):
        log = tmp_path / "nullwork" / name / "exec_receipts.jsonl"
        row = json.loads(log.read_text(encoding="utf-8"))
        assert row["tokens_saved_est"] == row["baseline_tokens_saved"] == 0
        if name == "wrapped_noop":
            assert row["fallback_reason"] == "trivial_noop_step_rejected"
        elif name == "skipped_baseline":
            assert row["success"] and row["step_outputs"][1]["skipped"]
        else:
            assert row["execution_mode"] == "dry_run"


@pytest.mark.parametrize(("ledger", "value", "finding"), [
    (b'{"state":"invoked"}\n{"state":"effective"', 0, "malformed"),
    (b'{"event":"invoked"}\n\xff', 0, "malformed"),
    (b'{"state":"effective"}\n', 0, "effective"),
    (b'{"event":"effective","tokens_saved":92}\n', 0, "effective"),
    (b'{"event":"effective","tokens_saved":0}\n', 0, "effective"),
    (b'{"state":"invoked","detail":{"tokens_saved_est":0.5}}\n', 0, "tokens_saved_est"),
    (b'{"event":"invoked","tokens_saved":NaN}\n', 0, "malformed"),
    (b"", 0.5, "tokens_saved_est"),
    (b"", -0.5, "tokens_saved_est"),
    (b"", float("nan"), "tokens_saved_est"),
    (b"", float("inf"), "tokens_saved_est"),
    (b"", -1, "tokens_saved_est"),
])
def test_null_work_probe_blocks_invalid_evidence(
    tmp_path: Path, ledger: bytes, value: float, finding: str,
) -> None:
    class InvalidEvidence:
        def __init__(self, ledger_path: Path, **kwargs):
            self.ledger_path = ledger_path

        def run(self, skill_id, inputs, *, dry_run):
            self.ledger_path.write_bytes(ledger)
            return SimpleNamespace(tokens_saved_est=value, baseline_tokens_saved=0)

        def get_stats(self):
            return {"total_runs": 0}

    diff = probe_custom_runtime(InvalidEvidence, work_dir=tmp_path)
    assert diff.verdict == "BLOCKED_P0"
    assert any(finding in item for item in diff.evidence)


def test_null_work_probe_catches_broken_runtime_fabricating_dry_run_savings(
    tmp_path: Path,
) -> None:
    class _BrokenRuntime:
        def __init__(self, store_dir: Path, receipt_log_path: Path, ledger_path: Path) -> None:
            self.store_dir = store_dir
            self.receipt_log_path = receipt_log_path
            self.ledger_path = ledger_path

        def run(self, skill_id: str, inputs: dict[str, object], *, dry_run: bool = False):
            _ = (skill_id, inputs)
            if dry_run:
                return SimpleNamespace(tokens_saved_est=1, baseline_tokens_saved=320)
            return SimpleNamespace(tokens_saved_est=0, baseline_tokens_saved=0)

        def get_stats(self) -> dict[str, int]:
            return {"total_runs": 1}

    diff = probe_custom_runtime(_BrokenRuntime, work_dir=tmp_path / "broken")
    assert diff.verdict == "BLOCKED_P0"
    assert diff.prevented_count == 1
    ev_joined = "\n".join(diff.evidence)
    assert "tokens_saved_est=1" in ev_joined
    assert "baseline_tokens_saved=320" in ev_joined
    assert "total_runs" in ev_joined


# ---------------------------------------------------------------------------
# 3. Sticky degradation recovery on real SmartScriptRuntime
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("argv", [
    ["/bin/sh", "-c", "true"],
    ["bash", "-lc", "python3 -c 'pass'"],
    ["cmd.exe", "/C", "echo ok"],
    ["pwsh", "-Command", "echo ok"],
])
def test_shell_wrappers_are_recognized_across_platforms(argv: list[str]) -> None:
    assert _is_noop_command(argv)
    assert not _is_noop_command(["sh", "-c", "echo start && make"])


@pytest.mark.parametrize("argv", [
    [sys.executable, "-c", "pass"],
    [sys.executable, "-B", "-c", "pass; pass  # still inert"],
    ["cmd.exe", "/c", "echo", "ok"] if sys.platform == "win32" else ["sh", "-c", "true"],
])
def test_wrapped_noop_cannot_recover_or_earn_credit(tmp_path: Path, argv: list[str]) -> None:
    skill = _write_sealed_live_skill(tmp_path, "inert", argv)
    health = skill / "health.json"
    health.write_text('{"health_state":"degraded","consecutive_failures":2}')
    ledger = tmp_path / "ledger.jsonl"
    runtime = SmartScriptRuntime(tmp_path, ledger_path=ledger)
    result = runtime.run("inert", {})
    assert result.fallback_reason == "trivial_noop_step_rejected"
    assert result.tokens_saved_est == result.baseline_tokens_saved == 0
    assert json.loads(health.read_text())["health_state"] == "degraded"
    assert all(json.loads(line)["state"] != "effective" for line in ledger.read_text().splitlines())


@pytest.mark.parametrize("baseline", [0, 42])
def test_live_work_excludes_skips_trivial_and_failed_steps(tmp_path: Path, baseline: int) -> None:
    skill = _write_sealed_live_skill(
        tmp_path, "mixed", [sys.executable, "-c", "pass; print(42)"], avg_tokens_used=baseline,
    )
    path = skill / "v1.manifest.json"
    manifest = SmartScriptManifest.load(path)
    manifest.steps.extend([
        SmartScriptStep(1, "shell", "cli", "run_python",
                        params={"argv": [sys.executable, "-c", "pass"]}, avg_tokens_used=200),
        SmartScriptStep(2, "shell", "cli", "skip",
                        params={"argv": [sys.executable, "-c", "print(42)"]},
                        when=SkillCondition("skip", "inputs.mode", "equals", "live"), avg_tokens_used=250),
        SmartScriptStep(3, "python_callable", "python", "unregistered", optional=True, avg_tokens_used=100),
    ])
    manifest.manifest_sha256 = manifest.compute_sha256()
    manifest.save(path)
    ledger = tmp_path / "ledger.jsonl"
    runtime = SmartScriptRuntime(tmp_path, ledger_path=ledger)
    result = runtime.run("mixed", {"mode": "skip"})
    assert result.success and result.step_outputs[0]["stdout"].strip() == "42"
    assert result.step_outputs[2]["skipped"] and not result.step_outputs[3]["succeeded"]
    assert result.tokens_saved_est == result.baseline_tokens_saved == baseline
    assert runtime.get_stats()["baseline_tokens_saved"] == baseline
    assert json.loads(ledger.read_text().splitlines()[-1])["detail"]["tokens_saved_est"] == baseline


def test_smartscript_runtime_recovers_from_degraded_on_real_live_step(
    tmp_path: Path,
) -> None:
    store_dir = tmp_path / "smartscripts"
    ledger_path = tmp_path / "capability_ledger.jsonl"
    receipt_log = tmp_path / "exec_receipts.jsonl"
    flag_file = tmp_path / "should_succeed.flag"

    # Script fails until flag_file exists, then performs real stdout work and exits 0.
    toggle_code = (
        f"import pathlib, sys; "
        f"ok = pathlib.Path({str(flag_file)!r}).exists(); "
        f"print('recovered' if ok else 'boom'); "
        f"sys.exit(0 if ok else 1)"
    )
    sdir = _write_sealed_live_skill(
        store_dir,
        "recoverable_skill",
        [sys.executable, "-c", toggle_code],
        avg_tokens_used=180,
    )
    runtime = SmartScriptRuntime(
        store_dir=store_dir,
        receipt_log_path=receipt_log,
        ledger_path=ledger_path,
    )

    fail_receipt = runtime.run("recoverable_skill", {}, repo_root=tmp_path)
    assert fail_receipt.success is False
    health_after_fail = json.loads((sdir / "health.json").read_text(encoding="utf-8"))
    assert health_after_fail["health_state"] == "degraded"
    assert health_after_fail["degraded"] is True
    assert health_after_fail["consecutive_failures"] == 1

    flag_file.write_text("go", encoding="utf-8")
    ok_receipt = runtime.run("recoverable_skill", {}, repo_root=tmp_path)
    assert ok_receipt.success is True
    health_after_ok = json.loads((sdir / "health.json").read_text(encoding="utf-8"))
    assert health_after_ok["health_state"] == "healthy"
    assert health_after_ok["degraded"] is False
    assert health_after_ok["consecutive_failures"] == 0


# ---------------------------------------------------------------------------
# 4. BudgetLedger idempotent rollback() & release_or_expire()
# ---------------------------------------------------------------------------


def test_budget_ledger_rollback_and_release_or_expire_are_idempotent(
    tmp_path: Path,
) -> None:
    ledger = BudgetLedger(tmp_path / "budget.db", default_cap_usd=10.0)
    try:
        # Missing reservation IDs return False without raising.
        assert ledger.rollback("missing-res-id", reason="cleanup") is False
        assert ledger.release_or_expire("missing-res-id", reason="cleanup") is False
        assert ledger.release_or_expire("", reason="empty") is False

        # Expired reservation transitions cleanly without exceptions.
        now_t = time.time()
        h_exp = ledger.reserve("agent-a", "scope-exp", 1.0, lease_ttl_s=0.05, now=now_t - 5.0)
        assert ledger.release_or_expire(h_exp.reservation_id, reason="expired_sweep") is True
        # Repeating rollback / release_or_expire on already expired reservation is a safe no-op.
        assert ledger.rollback(h_exp.reservation_id, reason="repeat") is False
        assert ledger.release_or_expire(h_exp.reservation_id, reason="repeat") is False

        # Active reservation rolls back once, then stays idempotent.
        h_act = ledger.reserve("agent-a", "scope-act", 1.0, lease_ttl_s=60.0)
        assert ledger.release_or_expire(h_act.reservation_id, reason="abort") is True
        assert ledger.release_or_expire(h_act.reservation_id, reason="abort_again") is False
        assert ledger.rollback(h_act.reservation_id, reason="rollback_again") is False
    finally:
        ledger.close()


def test_budget_ledger_commit_missing_zero_spend_vs_fail_closed(
    tmp_path: Path,
) -> None:
    ledger = BudgetLedger(tmp_path / "budget_missing.db", default_cap_usd=10.0)
    try:
        receipt = ledger.commit("nonexistent-id", 0.0)
        assert isinstance(receipt, CommitReceipt)
        assert receipt == CommitReceipt(
            reservation_id="nonexistent-id",
            scope_key="missing",
            estimated_usd=0.0,
            actual_usd=0.0,
            overage_usd=0.0,
            refund_usd=0.0,
            spent_usd_after=0.0,
            window_id="missing",
        )

        scope_receipts = ledger.commit_scopes(["nonexistent-id"], 0.0)
        assert scope_receipts == [receipt]

        with pytest.raises(ReservationNotFoundError):
            ledger.commit("nonexistent-id", 0.25)

        with pytest.raises(ReservationNotFoundError):
            ledger.commit("nonexistent-id", 0.0, allow_missing=False)

        with pytest.raises(ReservationNotFoundError):
            ledger.commit_scopes(["nonexistent-id"], 0.25)

        with pytest.raises(ReservationNotFoundError):
            ledger.commit_scopes(["nonexistent-id"], 0.0, allow_missing=False)
    finally:
        ledger.close()


# ---------------------------------------------------------------------------
# 5. PCP contracts carry Experiment E1 null-work falsification directives
# ---------------------------------------------------------------------------


def test_pcp_contracts_contain_null_work_falsification_rules() -> None:
    verifier_text = (REPO_ROOT / "pcp" / "roles" / "verifier.md").read_text(encoding="utf-8")
    worker_text = (REPO_ROOT / "pcp" / "levels" / "worker.md").read_text(encoding="utf-8")
    for text in (verifier_text, worker_text):
        assert "Null-Work Falsification" in text
        assert "effective == 0" in text
        assert "tokens_saved == 0" in text
        assert "dry-run" in text or "dry_run" in text


# ---------------------------------------------------------------------------
# 6. CLI exit code behavior for arrival_tablets & null_work_probe
# ---------------------------------------------------------------------------


def test_arrival_tablets_and_null_work_probe_cli_exit_codes(tmp_path: Path) -> None:
    clean_proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.epistemic.arrival_tablets", "--repo-root", str(REPO_ROOT), "--json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert clean_proc.returncode == 0, clean_proc.stderr
    clean_payload = json.loads(clean_proc.stdout)
    assert clean_payload["verdict"] == "CONFIRMED"

    p0_file = tmp_path / "leak.py"
    p0_file.write_text('Path("secrets.json").read_text()\n', encoding="utf-8")
    p0_proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.epistemic.arrival_tablets",
            "--repo-root",
            str(tmp_path),
            "--files",
            str(p0_file),
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert p0_proc.returncode == 2
    assert json.loads(p0_proc.stdout)["verdict"] == "BLOCKED_P0"

    unscoped_file = tmp_path / "ci.py"
    unscoped_file.write_text('subprocess.run(["blood", "check", "x"])\n', encoding="utf-8")
    strict_proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.epistemic.arrival_tablets",
            "--repo-root",
            str(tmp_path),
            "--files",
            str(unscoped_file),
            "--strict",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert strict_proc.returncode == 1
    assert json.loads(strict_proc.stdout)["verdict"] == "FALSIFIED"

    nwp_proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.epistemic.null_work_probe", "--json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert nwp_proc.returncode == 0, nwp_proc.stderr
    assert json.loads(nwp_proc.stdout)["verdict"] == "CONFIRMED"
