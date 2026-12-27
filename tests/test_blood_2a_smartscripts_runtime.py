"""Blood 2A SmartScripts native runtime contract and live CLI integration tests."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SMARTSCRIPTS_DIR = REPO_ROOT / "fractalpus-native" / "smartscripts"
PACKS_DIR = SMARTSCRIPTS_DIR / "packs"
MINER_DIR = SMARTSCRIPTS_DIR / "miner"
VERIFY_PROOFS_DIR = SMARTSCRIPTS_DIR / "verify_proofs"
NEG_COMPILE_DIR = SMARTSCRIPTS_DIR / "neg_compile_test"
TOOLCHAIN_DIR = REPO_ROOT / "fractalpus-native" / "toolchain"
DEFAULT_BLOOD_BIN = Path(r"D:\Fractalpus-ops\research\blood\l2_b\bin\bin\blood.exe")

ALL_PACKAGE_DIRS = (
    SMARTSCRIPTS_DIR,
    PACKS_DIR,
    MINER_DIR,
    VERIFY_PROOFS_DIR,
)
LINTED_PACKAGE_DIRS = (
    SMARTSCRIPTS_DIR,
    PACKS_DIR,
    MINER_DIR,
    VERIFY_PROOFS_DIR,
)
EXPECTED_FLEET_PACKS = (
    "ci-unblock",
    "merge-closeout",
    "pre-pr-verify",
    "retire-and-prune",
    "seed-epic-tree",
    "shift-rotate",
)
EXPECTED_STACKS = ("python", "rust", "ts", "godot", "blood")
RETIRE_AND_PRUNE_NATIVE_TOKENS = (
    "fractalpus-native",
    "bus-comms",
    "directory",
    "unregister",
    "--ops-dir",
    "--target",
    "archive_lane_card",
)


@dataclass(frozen=True)
class BuiltCli:
    blood_bin: Path
    exe_path: Path
    db_path: Path


def _discover_blood_bin() -> Path | None:
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p
    for candidate in ("blood.exe", "blood"):
        tc_bin = TOOLCHAIN_DIR / candidate
        if tc_bin.is_file():
            return tc_bin
    which_bin = shutil.which("blood")
    if which_bin:
        p = Path(which_bin)
        if p.is_file():
            return p
    if DEFAULT_BLOOD_BIN.is_file():
        return DEFAULT_BLOOD_BIN
    return None


def _parse_json_stdout(result: subprocess.CompletedProcess[str], label: str) -> Any:
    raw = result.stdout.strip()
    assert raw, (
        f"{label}: expected JSON on stdout, got empty output.\n"
        f"STDERR:\n{result.stderr}"
    )
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"{label}: stdout is not valid JSON ({exc}):\n{raw}\nSTDERR:\n{result.stderr}"
        ) from exc


def _write_ci_unblock_manifest(path: Path) -> Path:
    manifest = {
        "skill_id": "ci-unblock",
        "workflow_name": "Fleet CI Unblock",
        "enabled": True,
        "degraded": False,
        "consecutive_failures": 0,
        "deopt_policy": {
            "degrade_after": 1,
            "max_consecutive_failures": 3,
            "rollback_to_previous": True,
        },
        "input_schema": [
            {
                "name": "repo_root",
                "param_type": "str",
                "required": True,
            },
            {
                "name": "run_id",
                "param_type": "str",
                "required": False,
                "default": "",
            },
            {
                "name": "dry_run",
                "param_type": "bool",
                "required": False,
                "default": "false",
            },
        ],
        "preconditions": [
            {
                "name": "repo_root_non_empty",
                "field_path": "inputs.repo_root",
                "operator": "non_empty",
            }
        ],
        "steps": [
            {
                "step_index": 0,
                "action": "fleet.ci_unblock.inspect",
                "step_kind": "command",
                "modality": "cli",
                "expected_exit_code": 0,
                "optional": False,
                "avg_tokens_used": 320,
                "params": {
                    "command": "echo",
                    "args": "{{repo_root}} {{run_id}}",
                },
            }
        ],
        "postconditions": [
            {
                "name": "exit_zero",
                "field_path": "outputs.exit_code",
                "operator": "equals",
                "expected": "0",
            }
        ],
    }
    path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return path


def _write_sample_wal(path: Path) -> Path:
    records = [
        {
            "trajectory_id": "traj-1",
            "workflow_name": "ci_verify",
            "verified": True,
            "steps": [
                {
                    "tool": "shell",
                    "command": "pytest tests/test_alpha.py -q",
                    "exit_code": 0,
                    "latency_ms": 120,
                    "tokens_used": 250,
                },
                {
                    "tool": "shell",
                    "command": "ruff check fractalpus/smartscripts",
                    "exit_code": 0,
                    "latency_ms": 40,
                    "tokens_used": 100,
                },
            ],
        },
        {
            "trajectory_id": "traj-2",
            "workflow_name": "ci_verify",
            "verified": True,
            "steps": [
                {
                    "tool": "shell",
                    "command": "pytest tests/test_alpha.py -q",
                    "exit_code": 0,
                    "latency_ms": 110,
                    "tokens_used": 240,
                },
                {
                    "tool": "shell",
                    "command": "ruff check fractalpus/smartscripts",
                    "exit_code": 0,
                    "latency_ms": 38,
                    "tokens_used": 95,
                },
            ],
        },
        {
            "trajectory_id": "traj-3",
            "workflow_name": "ci_verify",
            "verified": True,
            "steps": [
                {
                    "tool": "shell",
                    "command": "pytest tests/test_alpha.py -q",
                    "exit_code": 0,
                    "latency_ms": 115,
                    "tokens_used": 245,
                }
            ],
        },
    ]
    lines = [json.dumps(rec) for rec in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _extract_pack_ids(payload: Any) -> set[str]:
    items: list[Any]
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        if isinstance(payload.get("packs"), list):
            items = payload["packs"]
        elif isinstance(payload.get("items"), list):
            items = payload["items"]
        else:
            items = list(payload.values())
    else:
        return set()

    ids: set[str] = set()
    for item in items:
        if isinstance(item, str):
            ids.add(item)
        elif isinstance(item, dict):
            for key in ("skill_id", "id", "name"):
                val = item.get(key)
                if isinstance(val, str) and val:
                    ids.add(val)
                    break
    return ids


def _extract_motifs(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [m for m in payload if isinstance(m, dict)]
    if isinstance(payload, dict):
        motifs = payload.get("motifs")
        if isinstance(motifs, list):
            return [m for m in motifs if isinstance(m, dict)]
    return []


# ---------------------------------------------------------------------------
# 1. Static contract checks (always run even without Blood binary)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("pkg_dir", ALL_PACKAGE_DIRS, ids=lambda p: p.name)
def test_package_blood_exists_and_valid(pkg_dir: Path) -> None:
    pkg_path = pkg_dir / "package.blood"
    assert pkg_path.is_file(), f"Missing {pkg_path}"
    text = pkg_path.read_text(encoding="utf-8")
    assert "Package {" in text, f"Expected 'Package {{' in {pkg_path}"
    assert "name:" in text, f"Expected 'name:' in {pkg_path}"


@pytest.mark.parametrize("pkg_dir", LINTED_PACKAGE_DIRS, ids=lambda p: p.name)
def test_blood_lint_json_exists_and_valid(pkg_dir: Path) -> None:
    lint_path = pkg_dir / "blood-lint.json"
    assert lint_path.is_file(), f"Missing {lint_path}"
    data = json.loads(lint_path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"Expected JSON object in {lint_path}"


def _strip_line_comments(source: str) -> str:
    return "\n".join(line.split("//", 1)[0] for line in source.splitlines())


def test_zero_unsafe_or_std_map_in_smartscripts_sources() -> None:
    banned_patterns = (
        ("std.Unsafe", re.compile(r"\bstd\.Unsafe\b")),
        ("std.Map", re.compile(r"\bstd\.Map\b")),
    )
    violations: list[str] = []
    blood_files = sorted(
        p
        for p in SMARTSCRIPTS_DIR.rglob("*.blood")
        if NEG_COMPILE_DIR not in p.parents
    )
    assert blood_files, f"No .blood files found under {SMARTSCRIPTS_DIR}"

    for path in blood_files:
        code = _strip_line_comments(path.read_text(encoding="utf-8"))
        for label, pattern in banned_patterns:
            if pattern.search(code):
                rel = path.relative_to(SMARTSCRIPTS_DIR)
                violations.append(f"{rel}: contains banned token {label!r}")

    assert not violations, "\n".join(violations)


# ---------------------------------------------------------------------------
# 2. Live Blood package checks & release build fixture
# ---------------------------------------------------------------------------


def _isolated_db(default: Path) -> Path:
    """Allow a serial worker to supply its own disposable Blood store."""
    override = os.environ.get("FRACTALPUS_BLOOD_TEST_DB")
    return Path(override).resolve() if override else default


@pytest.fixture(scope="module")
def built_cli(tmp_path_factory: pytest.TempPathFactory) -> BuiltCli:
    blood_bin = _discover_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood compiler binary not found (set BLOOD_BIN or install blood)")

    build_dir = tmp_path_factory.mktemp("blood_2a_smartscripts_build")
    tmp_db = _isolated_db(build_dir / "smartscripts_runtime.db")
    exe_name = "fractalpus-smartscripts.exe" if os.name == "nt" else "fractalpus-smartscripts"
    exe_path = build_dir / exe_name

    try:
        build_res = subprocess.run(
            [
                str(blood_bin),
                "build",
                "--release",
                "--db",
                str(tmp_db),
                "-o",
                str(exe_path),
            ],
            cwd=str(SMARTSCRIPTS_DIR),
            capture_output=True,
            text=True,
            timeout=240,
        )
        assert build_res.returncode == 0, (
            f"blood build --release failed (rc={build_res.returncode}):\n"
            f"STDOUT:\n{build_res.stdout}\nSTDERR:\n{build_res.stderr}"
        )
        assert exe_path.is_file(), f"Expected built binary at {exe_path}"
        yield BuiltCli(blood_bin=blood_bin, exe_path=exe_path, db_path=tmp_db)
    finally:
        subprocess.run(
            [str(blood_bin), "cache", "prune", "--db", str(tmp_db)],
            cwd=str(SMARTSCRIPTS_DIR),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )


@pytest.mark.parametrize("pkg_dir", ALL_PACKAGE_DIRS, ids=lambda p: p.name)
def test_live_blood_check_lint_and_test(pkg_dir: Path, tmp_path: Path) -> None:
    blood_bin = _discover_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood compiler binary not found (set BLOOD_BIN or install blood)")

    tmp_db = _isolated_db(tmp_path / f"{pkg_dir.name}_cache.db")
    # An explicit DB stays bound to its first checkout. The proof package
    # is outside workspace.blood, so load it and check that exact snapshot.
    separate = pkg_dir == VERIFY_PROOFS_DIR and bool(os.getenv("FRACTALPUS_BLOOD_TEST_DB"))
    flags = ["--db", str(tmp_db)]
    try:
        if separate:
            subprocess.run([str(blood_bin), "load", ".", *flags], cwd=pkg_dir, check=True, timeout=180)
            flags.append("--frozen")
        check_res = subprocess.run(
            [str(blood_bin), "check", *flags],
            cwd=str(pkg_dir),
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert check_res.returncode == 0, (
            f"blood check failed in {pkg_dir.name} (rc={check_res.returncode}):\n"
            f"STDOUT:\n{check_res.stdout}\nSTDERR:\n{check_res.stderr}"
        )

        lint_res = subprocess.run(
            [str(blood_bin), "lint", *flags],
            cwd=str(pkg_dir),
            capture_output=True,
            text=True,
            timeout=180,
        )
        lint_combined = lint_res.stdout + "\n" + lint_res.stderr
        assert lint_res.returncode == 0, (
            f"blood lint failed in {pkg_dir.name} (rc={lint_res.returncode}):\n{lint_combined}"
        )
        assert "0 lint findings" in lint_combined, (
            f"Expected '0 lint findings' in {pkg_dir.name}:\n{lint_combined}"
        )

        test_res = subprocess.run(
            [str(blood_bin), "test", *flags],
            cwd=str(pkg_dir),
            capture_output=True,
            text=True,
            timeout=180,
        )
        test_combined = test_res.stdout + "\n" + test_res.stderr
        assert test_res.returncode == 0, (
            f"blood test failed in {pkg_dir.name} (rc={test_res.returncode}):\n{test_combined}"
        )
        assert "failed=0" in test_combined, (
            f"Expected 'failed=0' in {pkg_dir.name}:\n{test_combined}"
        )
        passed_match = re.search(r"\bpassed=(\d+)\b", test_combined)
        assert passed_match is not None and int(passed_match.group(1)) >= 1, (
            f"Expected passed >= 1 in {pkg_dir.name}:\n{test_combined}"
        )
    finally:
        if separate:
            subprocess.run(
                [str(blood_bin), "load", ".", "--db", str(tmp_db)],
                cwd=SMARTSCRIPTS_DIR, check=True, timeout=180,
            )
        subprocess.run(
            [str(blood_bin), "cache", "prune", "--db", str(tmp_db)],
            cwd=str(pkg_dir),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )


def test_live_neg_compile_test_fails(tmp_path: Path) -> None:
    blood_bin = _discover_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood compiler binary not found (set BLOOD_BIN or install blood)")

    assert NEG_COMPILE_DIR.is_dir(), f"Missing {NEG_COMPILE_DIR}"
    tmp_db = _isolated_db(tmp_path / "neg_compile_cache.db")
    try:
        # Checked load explicitly targets this standalone package even
        # when the worker DB already contains the main workspace.
        res = subprocess.run(
            [str(blood_bin), "load", ".", "--db", str(tmp_db)],
            cwd=str(NEG_COMPILE_DIR),
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert res.returncode != 0, (
            f"Expected neg_compile_test to fail compilation, but rc=0!\n"
            f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
        diagnostics = res.stdout + res.stderr
        assert "std.Unsafe" in diagnostics and "std.sys.Net" in diagnostics, diagnostics
    finally:
        subprocess.run(
            [str(blood_bin), "cache", "prune", "--db", str(tmp_db)],
            cwd=str(NEG_COMPILE_DIR),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )


# ---------------------------------------------------------------------------
# 3. Live CLI subcommand tests against compiled release binary
# ---------------------------------------------------------------------------


def test_cli_run_preserves_run_id_str_and_writes_ledger(
    built_cli: BuiltCli, tmp_path: Path
) -> None:
    manifest_path = _write_ci_unblock_manifest(tmp_path / "ci_unblock.manifest.json")
    ledger_path = tmp_path / "ledger.jsonl"

    run_res = subprocess.run(
        [
            str(built_cli.exe_path),
            "run",
            "--manifest",
            str(manifest_path),
            "--input",
            "repo_root=.",
            "--input",
            "run_id=51884702668",
            "--dry-run",
            "--ledger",
            str(ledger_path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run_res.returncode == 0, (
        f"run failed (rc={run_res.returncode}):\n"
        f"STDOUT:\n{run_res.stdout}\nSTDERR:\n{run_res.stderr}"
    )
    data = _parse_json_stdout(run_res, "run")
    assert data.get("ok") is True, f"Expected ok=True: {data}"
    assert data.get("dry_run") is True, f"Expected dry_run=True: {data}"
    inputs = data.get("inputs")
    assert isinstance(inputs, dict), f"Expected dict 'inputs': {data}"
    assert isinstance(inputs.get("run_id"), str), (
        f"Expected run_id to remain str, got {type(inputs.get('run_id')).__name__}: {inputs!r}"
    )
    assert inputs["run_id"] == "51884702668", f"Unexpected run_id: {inputs['run_id']!r}"
    for key in ("latency_us", "tokens_saved", "invoked", "executed", "effective"):
        assert key in data, f"Missing {key!r} in run JSON: {data}"
    assert data["invoked"] == 1, f"Expected invoked==1 on dry-run: {data}"
    assert data["executed"] == 0, f"Expected executed==0 on dry-run: {data}"
    assert data["effective"] == 0, f"Expected effective==0 on dry-run: {data}"
    assert data["tokens_saved"] == 0, f"Expected tokens_saved==0 on dry-run: {data}"
    assert data["steps_executed"] == 0, f"Expected steps_executed==0 on dry-run: {data}"

    assert ledger_path.is_file(), f"Expected ledger file at {ledger_path}"
    ledger_res = subprocess.run(
        [
            str(built_cli.exe_path),
            "ledger",
            "summary",
            "--path",
            str(ledger_path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert ledger_res.returncode == 0, (
        f"ledger summary failed (rc={ledger_res.returncode}):\n"
        f"STDOUT:\n{ledger_res.stdout}\nSTDERR:\n{ledger_res.stderr}"
    )
    summary = _parse_json_stdout(ledger_res, "ledger summary")
    assert summary["invoked"] == 1, f"Expected invoked == 1 on dry-run: {summary}"
    assert summary["executed"] == 0, f"Expected executed == 0 on dry-run: {summary}"
    assert summary["effective"] == 0, f"Expected effective == 0 on dry-run: {summary}"
    assert "total_ms" in summary, f"Missing total_ms: {summary}"
    assert summary["total_tokens_saved"] == 0, (
        f"Expected total_tokens_saved == 0 on dry-run: {summary}"
    )


@pytest.mark.parametrize("failure", ["optional-unexpected-zero", "required-missing-file"])
def test_cli_failed_run_discards_prior_savings(
    built_cli: BuiltCli, tmp_path: Path, failure: str
) -> None:
    target = tmp_path / "status.txt"
    target.write_text("healthy", encoding="utf-8")
    read = {"action": target.as_posix(), "step_kind": "fs_read", "avg_tokens_used": 320}
    if failure == "optional-unexpected-zero":
        failed_step = {
            "action": "hostname.exe" if os.name == "nt" else "true",
            "expected_exit_code": 1,
            "optional": True,
        }
    else:
        failed_step = {**read, "action": (tmp_path / "missing.txt").as_posix()}
    manifest = {
        "skill_id": "failed-run",
        "workflow_name": "Failed run",
        "steps": [read, failed_step],
    }
    path = tmp_path / "failed.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    ledger = tmp_path / "ledger.jsonl"
    result = subprocess.run(
        [str(built_cli.exe_path), "run", "--manifest", str(path), "--ledger", str(ledger)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    receipt = _parse_json_stdout(result, failure)
    assert result.returncode == 1, receipt
    assert receipt["ok"] is False
    assert receipt["effective"] == receipt["tokens_saved"] == 0
    if failure == "optional-unexpected-zero":
        assert receipt["steps_executed"] == 2
        assert receipt["exit_code"] != 0
        rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
        assert [row["event"] for row in rows] == ["invoked", "executed"]
        assert rows[-1]["exit_code"] == receipt["exit_code"]
        assert all(row["tokens_saved"] == 0 for row in rows)
    else:
        assert receipt["error"] == "step_failed"
        assert "missing.txt" in receipt["message"]
        assert not ledger.exists()


def test_cli_run_live_fs_read_step_records_effective_and_tokens_saved(
    built_cli: BuiltCli, tmp_path: Path
) -> None:
    target_file = tmp_path / "health.txt"
    target_file.write_text("status=healthy\n", encoding="utf-8")
    manifest = {
        "skill_id": "live-fs-read-check",
        "workflow_name": "Live FS Read Check",
        "enabled": True,
        "degraded": False,
        "consecutive_failures": 0,
        "deopt_policy": {
            "degrade_after": 1,
            "max_consecutive_failures": 3,
            "rollback_to_previous": True,
        },
        "input_schema": [
            {
                "name": "target_path",
                "param_type": "str",
                "required": True,
            }
        ],
        "preconditions": [
            {
                "name": "target_non_empty",
                "field_path": "inputs.target_path",
                "operator": "non_empty",
            }
        ],
        "steps": [
            {
                "step_index": 0,
                "action": "fs.read_health",
                "step_kind": "fs_read",
                "modality": "fs",
                "expected_exit_code": 0,
                "optional": False,
                "avg_tokens_used": 320,
                "params": {
                    "path": "{{target_path}}",
                },
            }
        ],
        "postconditions": [
            {
                "name": "has_healthy",
                "field_path": "steps.0.outputs.stdout",
                "operator": "contains",
                "expected": "healthy",
            }
        ],
    }
    manifest_path = tmp_path / "live_fs_read.manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    ledger_path = tmp_path / "live_ledger.jsonl"

    run_res = subprocess.run(
        [
            str(built_cli.exe_path),
            "run",
            "--manifest",
            str(manifest_path),
            "--input",
            f"target_path={target_file.as_posix()}",
            "--ledger",
            str(ledger_path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run_res.returncode == 0, (
        f"live fs_read run failed (rc={run_res.returncode}):\n"
        f"STDOUT:\n{run_res.stdout}\nSTDERR:\n{run_res.stderr}"
    )
    data = _parse_json_stdout(run_res, "live fs_read run")
    assert data["ok"] is True
    assert data["dry_run"] is False
    assert data["steps_executed"] == 1
    assert data["executed"] == 1
    assert data["effective"] == 1
    assert data["tokens_saved"] == 320
    assert data["latency_us"] > 0

    ledger_res = subprocess.run(
        [
            str(built_cli.exe_path),
            "ledger",
            "summary",
            "--path",
            str(ledger_path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert ledger_res.returncode == 0, (
        f"live ledger summary failed (rc={ledger_res.returncode}):\n"
        f"STDOUT:\n{ledger_res.stdout}\nSTDERR:\n{ledger_res.stderr}"
    )
    summary = _parse_json_stdout(ledger_res, "live ledger summary")
    assert summary["invoked"] == 1
    assert summary["executed"] == 1
    assert summary["effective"] == 1
    assert summary["total_tokens_saved"] == 320


def test_cli_run_empty_steps_null_work_records_zero_effective(
    built_cli: BuiltCli, tmp_path: Path
) -> None:
    manifest = {
        "skill_id": "empty-steps-null-work",
        "workflow_name": "Empty Steps Null Work",
        "enabled": True,
        "degraded": False,
        "consecutive_failures": 0,
        "deopt_policy": {
            "degrade_after": 1,
            "max_consecutive_failures": 3,
            "rollback_to_previous": True,
        },
        "input_schema": [
            {
                "name": "repo_root",
                "param_type": "str",
                "required": True,
            }
        ],
        "preconditions": [],
        "steps": [],
        "postconditions": [
            {
                "name": "exit_zero",
                "field_path": "outputs.exit_code",
                "operator": "equals",
                "expected": "0",
            }
        ],
    }
    manifest_path = tmp_path / "empty_steps.manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    ledger_path = tmp_path / "empty_ledger.jsonl"

    run_res = subprocess.run(
        [
            str(built_cli.exe_path),
            "run",
            "--manifest",
            str(manifest_path),
            "--input",
            "repo_root=.",
            "--ledger",
            str(ledger_path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run_res.returncode == 0, (
        f"empty steps run failed (rc={run_res.returncode}):\n"
        f"STDOUT:\n{run_res.stdout}\nSTDERR:\n{run_res.stderr}"
    )
    data = _parse_json_stdout(run_res, "empty steps run")
    assert data["ok"] is True
    assert data["dry_run"] is False
    assert data["steps_executed"] == 0
    assert data["executed"] == 0
    assert data["effective"] == 0
    assert data["tokens_saved"] == 0

    ledger_res = subprocess.run(
        [
            str(built_cli.exe_path),
            "ledger",
            "summary",
            "--path",
            str(ledger_path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert ledger_res.returncode == 0, (
        f"empty ledger summary failed (rc={ledger_res.returncode}):\n"
        f"STDOUT:\n{ledger_res.stdout}\nSTDERR:\n{ledger_res.stderr}"
    )
    summary = _parse_json_stdout(ledger_res, "empty ledger summary")
    assert summary["invoked"] == 1
    assert summary["executed"] == 0
    assert summary["effective"] == 0
    assert summary["total_tokens_saved"] == 0


def test_cli_run_rejects_shell_injection_fail_closed(
    built_cli: BuiltCli, tmp_path: Path
) -> None:
    manifest_path = _write_ci_unblock_manifest(tmp_path / "ci_unblock.manifest.json")

    res = subprocess.run(
        [
            str(built_cli.exe_path),
            "run",
            "--manifest",
            str(manifest_path),
            "--input",
            "repo_root=foo; rm -rf /",
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert res.returncode != 0, (
        f"Expected non-zero exit code for shell injection payload, got rc=0!\n"
        f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    )


def test_cli_packs_list_and_show_retire_and_prune(built_cli: BuiltCli) -> None:
    list_res = subprocess.run(
        [str(built_cli.exe_path), "packs", "list"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert list_res.returncode == 0, (
        f"packs list failed (rc={list_res.returncode}):\n"
        f"STDOUT:\n{list_res.stdout}\nSTDERR:\n{list_res.stderr}"
    )
    list_data = _parse_json_stdout(list_res, "packs list")
    found_ids = _extract_pack_ids(list_data)
    missing = sorted(set(EXPECTED_FLEET_PACKS) - found_ids)
    assert not missing, f"Missing fleet packs {missing}; got {sorted(found_ids)} in {list_data}"

    show_res = subprocess.run(
        [str(built_cli.exe_path), "packs", "show", "retire-and-prune"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert show_res.returncode == 0, (
        f"packs show retire-and-prune failed (rc={show_res.returncode}):\n"
        f"STDOUT:\n{show_res.stdout}\nSTDERR:\n{show_res.stderr}"
    )
    show_data = _parse_json_stdout(show_res, "packs show retire-and-prune")
    show_text = json.dumps(show_data)
    for token in RETIRE_AND_PRUNE_NATIVE_TOKENS:
        assert token in show_text, (
            f"Expected native retire-and-prune token {token!r} in pack details: {show_text}"
        )
    assert "fractalpus bus retire" not in show_text
    assert "python_callable" not in show_text

    unknown_res = subprocess.run(
        [str(built_cli.exe_path), "packs", "show", "does-not-exist-pack"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert unknown_res.returncode != 0, (
        f"Expected non-zero exit code for unknown pack ID, got rc=0!\n"
        f"STDOUT:\n{unknown_res.stdout}\nSTDERR:\n{unknown_res.stderr}"
    )


@pytest.mark.parametrize("stack", EXPECTED_STACKS)
def test_cli_packs_stack_supported(built_cli: BuiltCli, stack: str) -> None:
    res = subprocess.run(
        [str(built_cli.exe_path), "packs", "stack", stack],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert res.returncode == 0, (
        f"packs stack {stack} failed (rc={res.returncode}):\n"
        f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    )
    data = _parse_json_stdout(res, f"packs stack {stack}")
    if isinstance(data, list):
        assert data and all(isinstance(item, dict) for item in data), (
            f"Expected non-empty list of pack objects for stack {stack}: {data}"
        )
        assert any(
            item.get("stack") == stack or stack in str(item.get("skill_id", ""))
            for item in data
        ), f"Expected pack matching stack {stack!r}, got: {data}"
    elif isinstance(data, dict):
        assert data, f"Expected non-empty dict for stack {stack}: {data}"
        assert (
            data.get("stack") == stack
            or stack in str(data.get("skill_id", ""))
            or "packs" in data
        ), f"Expected pack dict matching stack {stack!r}, got: {data}"
    else:
        raise AssertionError(
            f"Expected dict or list for stack {stack}, got {type(data).__name__}: {data}"
        )


def test_cli_packs_stack_unknown_fails(built_cli: BuiltCli) -> None:
    res = subprocess.run(
        [str(built_cli.exe_path), "packs", "stack", "cobol"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert res.returncode != 0, (
        f"Expected non-zero exit code for unknown stack, got rc=0!\n"
        f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    )


def test_cli_run_input_only_dry_run_without_flag_executes_zero_steps(
    built_cli: BuiltCli, tmp_path: Path
) -> None:
    manifest_path = _write_ci_unblock_manifest(tmp_path / "ci_unblock_input_dry.manifest.json")
    ledger_path = tmp_path / "input_dry_ledger.jsonl"

    run_res = subprocess.run(
        [
            str(built_cli.exe_path),
            "run",
            "--manifest",
            str(manifest_path),
            "--input",
            "repo_root=.",
            "--input",
            "run_id=51884702668",
            "--input",
            "dry_run=true",
            "--ledger",
            str(ledger_path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run_res.returncode == 0, (
        f"input-only dry_run failed (rc={run_res.returncode}):\n"
        f"STDOUT:\n{run_res.stdout}\nSTDERR:\n{run_res.stderr}"
    )
    data = _parse_json_stdout(run_res, "input-only dry_run")
    assert data["ok"] is True
    assert data["dry_run"] is True
    assert data["steps_executed"] == 0
    assert data["executed"] == 0
    assert data["effective"] == 0
    assert data["tokens_saved"] == 0


def test_cli_mine_detects_recurring_motifs(built_cli: BuiltCli, tmp_path: Path) -> None:
    wal_path = _write_sample_wal(tmp_path / "trajectories.wal.jsonl")
    res = subprocess.run(
        [
            str(built_cli.exe_path),
            "mine",
            "--wal",
            str(wal_path),
            "--min-support",
            "2",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert res.returncode == 0, (
        f"mine failed (rc={res.returncode}):\n"
        f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    )
    data = _parse_json_stdout(res, "mine")
    motifs = _extract_motifs(data)
    assert motifs, f"Expected at least one recurring motif (>=2x), got: {data}"
    assert any(int(m.get("count", 0)) >= 2 for m in motifs), (
        f"Expected motif with count >= 2, got: {motifs}"
    )


def test_cli_shift_rotate_real_bus_comms_two_active_l0_cards_and_relative_repo_root(
    built_cli: BuiltCli, tmp_path: Path
) -> None:
    """Real end-to-end shift-rotate using compiled smartscripts + compiled bus_comms binaries.

    Exercises:
    - Two active L0 shift cards simultaneously on disk (shift-35 + shift-36)
    - Relative repo_root ('work') without double-joining to work/work/.ops
    - Exact directory ownership check via `bus-comms directory load` before child mutations
    - Active child rebound, retired child & successor NOT rebound/self-parented
    - Real RFC-3339 UTC archival timestamp parseable by shift_compactor._parse_utc_timestamp
    """
    from fractalpus.consolidation.shift_compactor import _parse_utc_timestamp

    bus_comms_dir = REPO_ROOT / "fractalpus-native" / "bus_comms"
    if not (bus_comms_dir / "package.blood").is_file():
        pytest.skip("bus_comms Blood package not present")

    bus_db = tmp_path / "bus_comms_e2e.db"
    bus_exe_name = "fractalpus-bus-comms.exe" if os.name == "nt" else "fractalpus-bus-comms"
    bus_exe = tmp_path / bus_exe_name
    try:
        build_bus = subprocess.run(
            [
                str(built_cli.blood_bin),
                "build",
                "--dev",
                "--db",
                str(bus_db),
                "-o",
                str(bus_exe),
            ],
            cwd=str(bus_comms_dir),
            capture_output=True,
            text=True,
            timeout=240,
        )
        assert build_bus.returncode == 0, (
            f"bus_comms build failed (rc={build_bus.returncode}):\n"
            f"STDOUT:\n{build_bus.stdout}\nSTDERR:\n{build_bus.stderr}"
        )

        # Create a relative repo_root='work' checkout under tmp_path with TWO active L0 cards
        # using realistic UUID conversation IDs matching production Fractalpus bus cards.
        old_cid = "00000000-0000-4000-8000-000000000035"
        new_cid = "00000000-0000-4000-8000-000000000036"
        work = tmp_path / "work"
        shifts_dir = work / ".ops" / "shifts"
        shifts_dir.mkdir(parents=True, exist_ok=True)
        (work / "SHIFT_HANDOFF.md").write_text("# Shift 35 -> 36 Handoff\n", encoding="utf-8")
        (work / "SHIFT_HANDOFF.json").write_text(
            json.dumps({"old_shift": old_cid, "new_shift": new_cid}),
            encoding="utf-8",
        )
        (shifts_dir / f"{old_cid}.json").write_text(
            json.dumps({
                "conversation_id": old_cid,
                "active": True,
                "status": "active",
                "level": "L0",
                "role": "l0",
            }),
            encoding="utf-8",
        )
        (shifts_dir / f"{new_cid}.json").write_text(
            json.dumps({
                "conversation_id": new_cid,
                "parent_conversation_id": old_cid,
                "active": True,
                "status": "active",
                "level": "L0",
                "role": "l0",
            }),
            encoding="utf-8",
        )
        (shifts_dir / "child-l1.json").write_text(
            json.dumps({
                "conversation_id": "child-l1",
                "parent_conversation_id": old_cid,
                "active": True,
                "status": "active",
                "level": "L1",
            }),
            encoding="utf-8",
        )
        (shifts_dir / "retired-child.json").write_text(
            json.dumps({
                "conversation_id": "retired-child",
                "parent_conversation_id": old_cid,
                "active": False,
                "retired": True,
                "status": "retired",
                "level": "L1",
            }),
            encoding="utf-8",
        )
        # Divergent-state children (Astra P1 #5a):
        # 1) card-retired-only: card is retired, manifest entry is unmarked active -> veto MUST prevent reparenting in manifest!
        # 2) manifest-retired-only: card is unmarked active, manifest entry is retired -> veto MUST prevent reparenting in card!
        (shifts_dir / "card-retired-only.json").write_text(
            json.dumps({
                "conversation_id": "card-retired-only",
                "parent_conversation_id": old_cid,
                "active": False,
                "retired": True,
                "status": "retired",
                "level": "L1",
            }),
            encoding="utf-8",
        )
        (shifts_dir / "manifest-retired-only.json").write_text(
            json.dumps({
                "conversation_id": "manifest-retired-only",
                "parent_conversation_id": old_cid,
                "active": True,
                "status": "active",
                "level": "L1",
            }),
            encoding="utf-8",
        )
        (shifts_dir / "manifest.json").write_text(
            json.dumps({
                "parent_conversation_id": old_cid,
                "conversations": [
                    {"conversation_id": "child-l1", "parent_conversation_id": old_cid, "active": True, "status": "active"},
                    {"conversation_id": "retired-child", "parent_conversation_id": old_cid, "retired": True, "status": "retired"},
                    {"conversation_id": "card-retired-only", "parent_conversation_id": old_cid, "active": True, "status": "active"},
                    {"conversation_id": "manifest-retired-only", "parent_conversation_id": old_cid, "retired": True, "status": "retired"},
                    {"conversation_id": new_cid, "parent_conversation_id": old_cid, "active": True, "status": "active"},
                    {"conversation_id": old_cid, "active": True, "status": "active"},
                ],
            }),
            encoding="utf-8",
        )

        # Register @l0 -> old_cid via the real bus_comms binary.
        reg_res = subprocess.run(
            [str(bus_exe), "directory", "register", "--ops-dir", str(work / ".ops")],
            input=json.dumps({
                "role_key": "@l0",
                "conversation_id": old_cid,
                "level": "L0",
                "role": "l0",
            }),
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert reg_res.returncode == 0, f"bus_comms register failed: {reg_res.stdout}\n{reg_res.stderr}"

        # Confirm the real multi-L0 condition: `bus_comms directory resolve --address @l0` returns BOTH L0s.
        probe_res = subprocess.run(
            [
                str(bus_exe),
                "directory",
                "resolve",
                "--ops-dir",
                str(work / ".ops"),
                "--shifts-dir",
                str(shifts_dir),
                "--address",
                "@l0",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert probe_res.returncode == 0, f"bus_comms resolve @l0 failed: {probe_res.stderr}"
        resolved_l0s = {item["conversation_id"] for item in _parse_json_stdout(probe_res, "resolve @l0")}
        assert resolved_l0s == {old_cid, new_cid}, f"Expected both L0 cards resolved, got {resolved_l0s}"

        # Expose a real native `fractalpus-native` executable on PATH forwarding `bus-comms ...` -> bus_exe.
        shim_dir = tmp_path / "bin"
        shim_dir.mkdir(exist_ok=True)
        shim_exe_name = "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"
        shim_exe = shim_dir / shim_exe_name
        shim_pkg = tmp_path / "shim_pkg"
        shim_pkg.mkdir(exist_ok=True)
        shim_db = tmp_path / "shim_e2e.db"
        (shim_pkg / "package.blood").write_text(
            'Package {\n    name: "fn_shim",\n    version: "0.1.0",\n    entry: "fn_shim.main",\n}\n',
            encoding="utf-8",
        )
        (shim_pkg / "main.blood").write_text(
            'namespace fn_shim\n\n'
            'pub fn main() -> u8 {\n'
            '    provide { std.sys.Host } {\n'
            '        let a = std.os.args()\n'
            '        let fwd: Vec<str> = []\n'
            '        for i in 1u64..a.len() {\n'
            '            fwd.push(a[i].clone())\n'
            '        }\n'
            '        let target = std.sys.Env.var("FRACTALPUS_TEST_BUS_EXE") ?? ""\n'
            '        let base = std.sys.command(target)\n'
            '        let cmd = std.sys.Command { args: fwd, ..base }\n'
            '        let out = std.sys.Process.run_status(cmd) catch { _ => return 127u8 }\n'
            '        let buf = std.bytes.Bytes.new()\n'
            '        buf.push_str(out.stdout)\n'
            '        let _ = try std.sys.Stdio.write_out(buf.view_of())\n'
            '        match out.status {\n'
            '            .Code { code } => code,\n'
            '            _ => 1u8,\n'
            '        }\n'
            '    }\n'
            '}\n',
            encoding="utf-8",
        )
        build_shim = subprocess.run(
            [
                str(built_cli.blood_bin),
                "build",
                "--dev",
                "--db",
                str(shim_db),
                "-o",
                str(shim_exe),
            ],
            cwd=str(shim_pkg),
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert build_shim.returncode == 0, (
            f"shim build failed (rc={build_shim.returncode}):\n"
            f"STDOUT:\n{build_shim.stdout}\nSTDERR:\n{build_shim.stderr}"
        )

        # Render the real built-in shift-rotate manifest directly from the compiled smartscripts CLI.
        show_res = subprocess.run(
            [str(built_cli.exe_path), "packs", "show", "shift-rotate"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert show_res.returncode == 0, f"packs show shift-rotate failed: {show_res.stderr}"
        manifest_path = tmp_path / "shift_rotate.manifest.json"
        manifest_path.write_text(show_res.stdout, encoding="utf-8")

        env = os.environ.copy()
        env["PATH"] = f"{shim_dir}{os.pathsep}{env.get('PATH', '')}"
        env["FRACTALPUS_TEST_BUS_EXE"] = str(bus_exe)
        ledger_path = tmp_path / "shift_rotate.ledger.jsonl"

        before_utc = datetime.now(timezone.utc)
        run_res = subprocess.run(
            [
                str(built_cli.exe_path),
                "run",
                "--manifest",
                str(manifest_path),
                "--input",
                "repo_root=work",
                "--input",
                f"old_shift_id={old_cid}",
                "--input",
                f"new_shift_id={new_cid}",
                "--ledger",
                str(ledger_path),
            ],
            cwd=str(tmp_path),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        after_utc = datetime.now(timezone.utc)
        assert run_res.returncode == 0, (
            f"live shift-rotate with real bus_comms failed (rc={run_res.returncode}):\n"
            f"STDOUT:\n{run_res.stdout}\nSTDERR:\n{run_res.stderr}"
        )
        data = _parse_json_stdout(run_res, "live shift-rotate")
        assert data["ok"] is True
        assert data["dry_run"] is False
        assert data["steps_executed"] == 10

        # No relative-root double join directory created!
        assert not (work / "work").exists(), "Relative repo_root was double-joined into work/work!"

        # Directory ownership points strictly to new_cid.
        bus_dir = json.loads((work / ".ops" / "bus_directory.json").read_text(encoding="utf-8"))
        assert bus_dir["entries"]["@l0"]["conversation_id"] == new_cid
        assert old_cid in bus_dir["entries"]["@l0"].get("previous_cids", [])

        # Active child rebound; retired child, both divergent-state retired children, and successor untouched.
        child_card = json.loads((shifts_dir / "child-l1.json").read_text(encoding="utf-8"))
        assert child_card["parent_conversation_id"] == new_cid
        assert child_card["previous_parent_conversation_id"] == old_cid

        retired_child = json.loads((shifts_dir / "retired-child.json").read_text(encoding="utf-8"))
        assert retired_child["parent_conversation_id"] == old_cid

        card_retired_only = json.loads((shifts_dir / "card-retired-only.json").read_text(encoding="utf-8"))
        assert card_retired_only["parent_conversation_id"] == old_cid

        manifest_retired_only = json.loads((shifts_dir / "manifest-retired-only.json").read_text(encoding="utf-8"))
        assert manifest_retired_only["parent_conversation_id"] == old_cid

        succ_card = json.loads((shifts_dir / f"{new_cid}.json").read_text(encoding="utf-8"))
        assert succ_card["parent_conversation_id"] == old_cid

        # Predecessor card archived with real CURRENT wall-clock RFC-3339 UTC timestamp (never epoch/stale).
        pred_card = json.loads((shifts_dir / f"{old_cid}.json").read_text(encoding="utf-8"))
        assert pred_card["retired"] is True
        assert pred_card["archived"] is True
        assert pred_card["active"] is False
        assert pred_card["status"] == "retired"
        assert pred_card["successor_cid"] == new_cid
        assert pred_card["retired_utc"] not in ("archived-native", "1970-01-01T00:00:00Z")
        ret_dt = _parse_utc_timestamp(pred_card["retired_utc"])
        arc_dt = _parse_utc_timestamp(pred_card["archived_utc"])
        assert ret_dt is not None and arc_dt is not None
        lo_utc = before_utc - timedelta(minutes=2)
        hi_utc = after_utc + timedelta(minutes=2)
        assert lo_utc <= ret_dt <= hi_utc, f"retired_utc {ret_dt} outside [{lo_utc}, {hi_utc}]"
        assert lo_utc <= arc_dt <= hi_utc, f"archived_utc {arc_dt} outside [{lo_utc}, {hi_utc}]"

        # Shift manifest updated cleanly without self-parenting successor or rebinding retired/divergent children.
        manifest_data = json.loads((shifts_dir / "manifest.json").read_text(encoding="utf-8"))
        assert manifest_data["parent_conversation_id"] == new_cid
        by_cid = {c["conversation_id"]: c for c in manifest_data["conversations"]}
        assert by_cid["child-l1"]["parent_conversation_id"] == new_cid
        assert by_cid["retired-child"]["parent_conversation_id"] == old_cid
        assert by_cid["card-retired-only"]["parent_conversation_id"] == old_cid
        assert by_cid["manifest-retired-only"]["parent_conversation_id"] == old_cid
        assert by_cid[new_cid]["parent_conversation_id"] == old_cid
        assert by_cid[old_cid]["retired"] is True
        m_ret_dt = _parse_utc_timestamp(by_cid[old_cid]["retired_utc"])
        assert m_ret_dt is not None and lo_utc <= m_ret_dt <= hi_utc
    finally:
        for db_dir, db_file in ((bus_comms_dir, bus_db), (tmp_path / "shim_pkg", tmp_path / "shim_e2e.db")):
            if db_dir.is_dir() and db_file.exists():
                try:
                    subprocess.run(
                        [str(built_cli.blood_bin), "cache", "prune", "--db", str(db_file)],
                        cwd=str(db_dir),
                        capture_output=True,
                        text=True,
                        timeout=60,
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    pass
                shutil.rmtree(db_file, ignore_errors=True)
