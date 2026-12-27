"""Shared release CLI and compiler checks with private pytest-owned stores."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "quality_gates"
NEG_EXFIL_DIR = CRATE_DIR / "neg_compile_test" / "neg_exfil"
_DEFAULT_BLOOD_EXE = Path(r"D:\Fractalpus-ops\research\blood\l2_b\bin\bin\blood.exe")
_EXE_SUFFIX = ".exe" if os.name == "nt" else ""


def _resolve_blood_bin() -> Path:
    for env_var in ("BLOOD_BIN", "FRACTALPUS_BLOOD_BIN"):
        env_val = os.environ.get(env_var)
        if env_val:
            resolved = shutil.which(env_val)
            if resolved:
                return Path(resolved).resolve()
            candidate = Path(env_val)
            if candidate.is_file():
                return candidate.resolve()
            pytest.skip(f"Blood compiler unavailable ({env_var}={env_val} not found)")
    on_path = shutil.which("blood")
    if on_path:
        return Path(on_path).resolve()
    if _DEFAULT_BLOOD_EXE.is_file():
        return _DEFAULT_BLOOD_EXE.resolve()
    pytest.skip("Blood compiler unavailable (set BLOOD_BIN or add blood to PATH)")


def _blood(db: Path, *args: str, cwd: Path = CRATE_DIR) -> subprocess.CompletedProcess[str]:
    binary = _resolve_blood_bin()
    return subprocess.run(
        [str(binary), "--db", str(db), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )


def _checked(db: Path, *args: str) -> str:
    proc = _blood(db, *args)
    output = f"{proc.stdout}\n{proc.stderr}"
    assert proc.returncode == 0, f"blood {args} failed ({proc.returncode}):\n{output}"
    return output


@contextmanager
def _store(tmp_path: Path) -> Iterator[Path]:
    db = tmp_path / "blood_db"
    try:
        yield db
    finally:
        if db.exists():
            _checked(db, "cache", "prune")


_RELEASE_BINARY = pytest.StashKey[Path]()


@pytest.fixture(scope="session")
def release_binary(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Path:
    # Each importing test module registers this fixture separately.
    if _RELEASE_BINARY in request.session.stash:
        return request.session.stash[_RELEASE_BINARY]
    build_dir = tmp_path_factory.mktemp("quality_gates_bin")
    exe = build_dir / f"fractalpus-quality-gates{_EXE_SUFFIX}"
    with _store(build_dir) as db:
        _checked(db, "build", "--release", "-o", str(exe))
    assert exe.is_file() and exe.stat().st_size > 0
    request.session.stash[_RELEASE_BINARY] = exe
    return exe


def test_blood_unified_check_lint_and_test(tmp_path: Path) -> None:
    with _store(tmp_path) as db:
        assert "0.0.23" in _checked(db, "--version")
        _checked(db, "check")
        lint = _checked(db, "lint")
        assert "0 lint findings" in lint and "warning[" not in lint.lower(), lint
        # The positional target also selects transitive callers in fractalpus_cli.
        # Keep the complete direct namespace, as verified with blood test --list.
        output = _checked(db, "test", "fractalpus_quality_gates", "-k", "fractalpus_quality_gates.")
        assert "failed=0" in output and "refused=0" in output, output
        assert "skipped=0" in output, output
        passed = re.search(r"passed=(\d+)", output)
        assert passed and int(passed.group(1)) >= 123, output


def test_neg_exfil_still_rejected_at_compile_time(tmp_path: Path) -> None:
    with _store(tmp_path) as db:
        proc = _blood(db, "check", cwd=NEG_EXFIL_DIR)
        combined = f"{proc.stdout}\n{proc.stderr}"
        assert proc.returncode != 0, combined
        assert any(m in combined for m in ("service_wiring", "std.sys.Net", "needs")), combined


def _run_cli(
    exe_path: Path,
    args: list[str],
    payload: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(exe_path), *args],
        input=payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def _parse_json_stdout(proc: subprocess.CompletedProcess[str]) -> dict:
    raw = proc.stdout.strip()
    assert raw, f"expected JSON stdout, got empty (stderr={proc.stderr!r})"
    data = json.loads(raw)
    assert isinstance(data, dict), f"expected JSON object, got {type(data).__name__}"
    return data


def run_gate(exe: Path, gate: str, payload: dict | str) -> dict:
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    proc = _run_cli(exe, [gate], raw)
    assert proc.returncode == 0, proc.stderr
    return _parse_json_stdout(proc)


def test_cli_randomness_failure_and_empty_benchmark(tmp_path: Path) -> None:
    """Inject an unavailable entropy source at the CLI boundary in a disposable build."""
    crate = tmp_path / "faults"
    crate.mkdir()
    for source in CRATE_DIR.glob("*.blood"):
        if source.name == "main.blood":
            dispatcher, entry, _ = source.read_text(encoding="utf-8").partition("pub fn main()")
            assert entry
            (crate / source.name).write_text(dispatcher, encoding="utf-8")
        elif not source.name.endswith("_tests.blood"):
            shutil.copyfile(source, crate / source.name)
    # Exercise the same dispatcher and benchmark without adding fault switches
    # or deterministic randomness to the production executable.
    (crate / "faults.blood").write_text(
        """namespace fractalpus_quality_gates

priv layer UnavailableRandom: std.sys.Random {
    fn bytes(n: u64) -> Vec<u8> fails { std.os.Errno } {
        fail std.os.Errno { code: 5 }
    }
}

pub fn main() -> u8 {
    provide { std.sys.SystemEnv, std.sys.SystemStdio, std.sys.SystemFs, UnavailableRandom, std.sys.Clock.Live } {
        let args = std.os.args()
        if args.len() > 0 && args[0] == "empty-bench" {
            let _ok = cli_write_line(cli_bench_report(0))
            return 0
        }
        cli_run()
    }
}
""",
        encoding="utf-8",
    )
    exe = tmp_path / f"faults-bin{_EXE_SUFFIX}"
    with _store(tmp_path) as db:
        proc = _blood(db, "build", "--release", "-o", str(exe), cwd=crate)
        assert proc.returncode == 0, proc.stdout + proc.stderr

    for gate in ("anti-sandbag", "elegance", "oss-shield"):
        result = run_gate(exe, gate, {"content": "x = 1"})
        assert result["passed"] is False
        assert "random" in json.dumps(result).lower()
    for gate in ("conformal-holdout", "proof-causal", "all"):
        result = run_gate(exe, gate, {"residuals": [0.1]})
        assert result["ok"] is False
        assert "random" in result["error"]

    empty = run_gate(exe, "empty-bench", "")
    assert empty["ok"] is False and "median_ms" not in json.dumps(empty)
    bench = _run_cli(exe, ["bench"])
    assert bench.returncode != 0
    assert _parse_json_stdout(bench)["ok"] is False


def test_packaged_cli_verify_falsify_repo_persistence_e2e(tmp_path: Path, release_binary: Path) -> None:
    """Genuine subprocess E2E test of the packaged executable's `verify --falsify --repo` flow."""
    # 1. Explicit `--self-check` exits 0 with all 4 packs firing; bare EOF without `--self-check` fails closed.
    sc_proc = _run_cli(release_binary, ["falsify", "--self-check", "--json"], "")
    assert sc_proc.returncode == 0, sc_proc.stderr + sc_proc.stdout
    sc_data = _parse_json_stdout(sc_proc)
    assert sc_data["ok"] is True and sc_data["self_check"] is True

    eof_proc = _run_cli(release_binary, ["falsify", "--json"], "")
    assert eof_proc.returncode == 1
    assert _parse_json_stdout(eof_proc)["error"] == "missing_evidence"

    # 2. Seed a real temporary repository `.ops/graveyard_witnesses.jsonl` with:
    #    - an active P0 witness
    #    - a sleep_autophagy drift row missing prevented_count (must survive two runs!)
    #    - a genuine zero-catch sleep_autophagy spam row (must be purged on run 1)
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)
    witness_file = ops_dir / "graveyard_witnesses.jsonl"
    seed_rows = [
        json.dumps({
            "witness_id": "e2e0111111111111",
            "schema_version": "1.0",
            "source": "astra_audit",
            "severity": "P0",
            "kind": "substring",
            "pattern": "FORBIDDEN_E2E_TOKEN",
            "target_glob": "src/**",
            "target_globs": ["src/**"],
            "title": "E2E forbidden token",
            "prevented_count": 0,
            "replay_count": 0,
            "active": True,
        }),
        json.dumps({
            "witness_id": "e2e0222222222222",
            "schema_version": "1.0",
            "source": "sleep_autophagy",
            "severity": "P1",
            "kind": "substring",
            "trigger_matcher": "ssot_drift:no_counter",
            "tags": ["ssot_drift"],
            "pattern": "DRIFT_E2E_TOKEN",
            "target_glob": "src/**",
            "target_globs": ["src/**"],
            "title": "Missing prevented_count keeper",
            "replay_count": 0,
            "active": True,
        }),
        json.dumps({
            "witness_id": "e2e0333333333333",
            "schema_version": "1.0",
            "source": "sleep_autophagy",
            "severity": "P1",
            "kind": "substring",
            "trigger_matcher": "ssot_drift:spam",
            "tags": ["ssot_drift"],
            "pattern": "SPAM_NOISE",
            "target_glob": "*",
            "target_globs": ["*"],
            "title": "Zero-catch spam",
            "prevented_count": 0,
            "replay_count": 2,
            "active": True,
        }),
    ]
    seed_text = "\n".join(seed_rows) + "\n"
    witness_file.write_text(seed_text, encoding="utf-8")

    # 3. Receipt-only `{"astra_receipts_jsonl":"{}"}` MUST fail closed without mutating disk!
    ro_proc = _run_cli(
        release_binary,
        ["verify", "--falsify", "--repo", str(repo), "--json"],
        json.dumps({"astra_receipts_jsonl": "{}"}),
    )
    assert ro_proc.returncode == 1
    ro_data = _parse_json_stdout(ro_proc)
    assert ro_data["error"] == "missing_evidence" and ro_data["persisted_to_repo"] is False
    assert witness_file.read_text(encoding="utf-8") == seed_text

    # 4. Run 1 (clean target): purges spam row, preserves missing-counter row WITHOUT prevented_count, persists!
    r1 = _run_cli(
        release_binary,
        ["verify", "--falsify", "--repo", str(repo), "--json"],
        json.dumps({"target_path": "src/clean.py", "target_content": "x = 1\n"}),
    )
    assert r1.returncode == 0, r1.stderr + r1.stdout
    d1 = _parse_json_stdout(r1)
    assert d1["ok"] is True and d1["persisted_to_repo"] is True and d1["purged_spam_count"] == 1
    rows_after_1 = [json.loads(line) for line in witness_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [r["witness_id"] for r in rows_after_1] == ["e2e0111111111111", "e2e0222222222222"]
    assert "prevented_count" not in rows_after_1[1]

    # 5. Run 2 (catch target): missing-counter row STILL survives purge, P0 witness catches and increments prevented_count!
    r2 = _run_cli(
        release_binary,
        ["verify", "--falsify", "--repo", str(repo), "--json"],
        json.dumps({"target_path": "src/regress.py", "target_content": "bad = 'FORBIDDEN_E2E_TOKEN'\n"}),
    )
    assert r2.returncode == 1
    d2 = _parse_json_stdout(r2)
    assert d2["ok"] is False and d2["persisted_to_repo"] is True and d2["purged_spam_count"] == 0
    assert d2["witness_replay"]["total_caught"] == 1
    rows_after_2 = [json.loads(line) for line in witness_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows_after_2) == 2
    assert rows_after_2[0]["prevented_count"] == 1 and rows_after_2[0]["replay_count"] == 2
    assert rows_after_2[1]["replay_count"] == 2 and "prevented_count" not in rows_after_2[1]
