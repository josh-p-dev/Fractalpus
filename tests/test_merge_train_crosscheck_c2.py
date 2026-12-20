"""Unit and integration tests for merge_train Seam 4 (gate_p0 crosscheck default & Jev ledger)."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import merge_train  # noqa: E402

_SCRIPT = _SCRIPTS_DIR / "merge_train.py"
_SENTINEL_KEY = "jev-test-sentinel-do-not-leak-12345"


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Bot")
    _git(repo, "config", "user.email", "test@example.com")

    (repo / "lib").mkdir()
    (repo / "lib" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "lib" / "state.py").write_text("FLAG = False\n", encoding="utf-8")
    (repo / "shared.txt").write_text("line1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")
    return repo


def _make_branch(repo: Path, name: str, files: dict[str, str | None], base: str = "main") -> str:
    _git(repo, "checkout", "-B", name, base)
    for rel, content in files.items():
        path = repo / rel
        if content is None:
            if path.exists():
                path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", f"commit on {name}")
    _git(repo, "checkout", base)
    return name


def _py_cmd(code: str) -> str:
    argv = [sys.executable, "-B", "-c", code]
    if os.name == "nt":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def _isolated_env(home_dir: Path, *, jev_api_key: str | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["HOME"] = str(home_dir)
    env["USERPROFILE"] = str(home_dir)
    if jev_api_key is None:
        env.pop("JEV_API_KEY", None)
    else:
        env["JEV_API_KEY"] = jev_api_key
    return env


def _run_cli(
    repo: Path,
    wt_root: Path,
    branches: list[str],
    *,
    env: dict[str, str] | None = None,
    base: str = "main",
    test_cmd: str = "",
    crosscheck_cmd: str | None = None,
    crosscheck_policy: str | None = None,
    no_crosscheck: bool = False,
    receipt_out: Path | None = None,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    cmd = [
        sys.executable,
        "-B",
        str(_SCRIPT),
        "run",
        "--branches",
        *branches,
        "--base",
        base,
        "--repo-root",
        str(repo),
        "--worktree-root",
        str(wt_root),
        "--json",
        "--test-cmd",
        test_cmd,
    ]
    if crosscheck_cmd is not None:
        cmd.extend(["--crosscheck-cmd", crosscheck_cmd])
    if crosscheck_policy is not None:
        cmd.extend(["--crosscheck-policy", crosscheck_policy])
    if no_crosscheck:
        cmd.append("--no-crosscheck")
    if receipt_out is not None:
        cmd.extend(["--receipt-out", str(receipt_out)])

    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )
    payload: dict[str, Any] = {}
    if proc.stdout.strip():
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            payload = {}
    return proc, payload


def _read_crosscheck_ledger_rows(repo: Path) -> list[dict[str, Any]]:
    ledger = repo / ".ops" / "routing_ledger.jsonl"
    if not ledger.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in ledger.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        obj = json.loads(line)
        if isinstance(obj, dict) and obj.get("subsystem") == "merge_train_crosscheck":
            rows.append(obj)
    return rows


# ---------------------------------------------------------------------------
# 1. evaluate_crosscheck_gate(..., policy="gate_p0")
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cc_result",
    [
        {"verdict": "interaction_detected"},
        {"verdict": "interaction_found"},
        {"verdict": "conflict"},
        {"verdict": "p0_conflict"},
        {"verdict": "error"},
        {"verdict": "timeout"},
        {"verdict": "no_interaction_in_probes", "p0_conflict": True},
        {"verdict": "skipped", "p0_conflict": True},
    ],
)
def test_evaluate_crosscheck_gate_p0_blocks_failures(cc_result: dict[str, Any]) -> None:
    passed, reason = merge_train.evaluate_crosscheck_gate(cc_result, policy="gate_p0")
    assert passed is False, f"Expected gate_p0 to block {cc_result!r}, got (True, {reason!r})"
    assert reason


@pytest.mark.parametrize(
    "verdict",
    ["no_interaction_in_probes", "skipped", "no_probes"],
)
def test_evaluate_crosscheck_gate_p0_passes_clean_verdicts(verdict: str) -> None:
    passed, reason = merge_train.evaluate_crosscheck_gate({"verdict": verdict}, policy="gate_p0")
    assert passed is True, f"Expected gate_p0 to pass verdict={verdict!r}, got ({passed}, {reason!r})"
    assert reason is None


def test_evaluate_crosscheck_gate_advisory_allows_interaction() -> None:
    passed, reason = merge_train.evaluate_crosscheck_gate(
        {"verdict": "interaction_found", "p0_conflict": True},
        policy="advisory",
    )
    assert passed is True
    assert reason is None


# ---------------------------------------------------------------------------
# 2. run_merge_train / CLI defaults for >= 2 branches & opt-outs
# ---------------------------------------------------------------------------


def test_two_branches_default_crosscheck_blocks_interaction_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wt"
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.delenv("JEV_API_KEY", raising=False)

    b1 = _make_branch(repo, "feat-a", {"a_flag.txt": "1\n"})
    b2 = _make_branch(repo, "feat-b", {"b_flag.txt": "1\n"})

    # Passes solo (only a_flag OR only b_flag), fails when both are present.
    probe = _py_cmd(
        "import pathlib, sys; "
        "both = pathlib.Path('a_flag.txt').exists() and pathlib.Path('b_flag.txt').exists(); "
        "sys.exit(1 if both else 0)"
    )
    receipt = merge_train.run_merge_train(
        branches=[b1, b2],
        base="main",
        test_cmd="",
        crosscheck_cmd=probe,
        repo_root=repo,
        worktree_root=wt_root,
    )

    assert receipt["status"] == "fail"
    assert receipt["failure_stage"] == "behavioral_crosscheck"
    cc = receipt["crosscheck_result"]
    assert cc["enabled"] is True
    assert cc["policy"] == "gate_p0"
    assert cc["verdict"] == "interaction_found"


def test_two_branches_default_crosscheck_passes_clean_prs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wt"
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.delenv("JEV_API_KEY", raising=False)

    b1 = _make_branch(repo, "clean-a", {"mod_a.py": "A = 1\n"})
    b2 = _make_branch(repo, "clean-b", {"mod_b.py": "B = 2\n"})
    probe = _py_cmd("import sys; sys.exit(0)")

    receipt = merge_train.run_merge_train(
        branches=[b1, b2],
        base="main",
        test_cmd="",
        crosscheck_cmd=probe,
        repo_root=repo,
        worktree_root=wt_root,
    )

    assert receipt["status"] == "pass"
    assert receipt["failure_stage"] is None
    cc = receipt["crosscheck_result"]
    assert cc["enabled"] is True
    assert cc["policy"] == "gate_p0"
    assert cc["verdict"] == "no_interaction_in_probes"


def test_cli_advisory_policy_allows_interaction_through(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wt"
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    env = _isolated_env(fake_home)

    b1 = _make_branch(repo, "adv-a", {"a_flag.txt": "1\n"})
    b2 = _make_branch(repo, "adv-b", {"b_flag.txt": "1\n"})
    probe = _py_cmd(
        "import pathlib, sys; "
        "both = pathlib.Path('a_flag.txt').exists() and pathlib.Path('b_flag.txt').exists(); "
        "sys.exit(1 if both else 0)"
    )

    proc, receipt = _run_cli(
        repo,
        wt_root,
        [b1, b2],
        env=env,
        crosscheck_cmd=probe,
        crosscheck_policy="advisory",
    )

    assert proc.returncode == 0, proc.stderr
    assert receipt["status"] == "pass"
    assert receipt["crosscheck_result"]["policy"] == "advisory"
    assert receipt["crosscheck_result"]["enabled"] is True
    assert receipt["crosscheck_result"]["verdict"] == "interaction_found"


def test_cli_no_crosscheck_and_python_false_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wt"
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    env = _isolated_env(fake_home)

    b1 = _make_branch(repo, "opt-a", {"a_flag.txt": "1\n"})
    b2 = _make_branch(repo, "opt-b", {"b_flag.txt": "1\n"})
    failing_probe = _py_cmd("import sys; sys.exit(1)")

    proc, cli_receipt = _run_cli(
        repo,
        wt_root,
        [b1, b2],
        env=env,
        crosscheck_cmd=failing_probe,
        no_crosscheck=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert cli_receipt["status"] == "pass"
    assert cli_receipt["crosscheck_result"]["enabled"] is False
    assert cli_receipt["crosscheck_result"]["verdict"] == "skipped"

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    py_receipt = merge_train.run_merge_train(
        branches=[b1, b2],
        base="main",
        test_cmd="",
        crosscheck=False,
        crosscheck_cmd=failing_probe,
        repo_root=repo,
        worktree_root=wt_root,
    )
    assert py_receipt["status"] == "pass"
    assert py_receipt["crosscheck_result"]["enabled"] is False
    assert py_receipt["crosscheck_result"]["verdict"] == "skipped"


# ---------------------------------------------------------------------------
# 3. Live Jev auto-detection vs offline fallback & secret non-leakage
# ---------------------------------------------------------------------------


def test_offline_fallback_sets_reason_and_writes_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import jev_adapter

    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wt"
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.setattr(jev_adapter, "is_configured", lambda: False)

    b1 = _make_branch(repo, "off-a", {"off_a.py": "A = 1\n"})
    b2 = _make_branch(repo, "off-b", {"off_b.py": "B = 2\n"})
    probe = _py_cmd("import sys; sys.exit(0)")

    receipt = merge_train.run_merge_train(
        branches=[b1, b2],
        base="main",
        test_cmd="",
        crosscheck_cmd=probe,
        repo_root=repo,
        worktree_root=wt_root,
    )
    assert receipt["status"] == "pass"

    rows = _read_crosscheck_ledger_rows(repo)
    assert len(rows) >= 1, "Expected structured merge_train_crosscheck row in .ops/routing_ledger.jsonl"
    row = rows[-1]
    required_keys = {
        "ts_utc",
        "subsystem",
        "policy",
        "verdict",
        "passed",
        "branch_count",
        "pairs_checked",
        "jev_live",
        "ranking_mode",
        "ranking_fallback_reason",
        "latency_ms",
    }
    assert required_keys.issubset(row.keys()), f"Missing keys: {required_keys - set(row.keys())}"
    assert isinstance(row["ts_utc"], str) and row["ts_utc"]
    assert row["subsystem"] == "merge_train_crosscheck"
    assert row["policy"] == "gate_p0"
    assert row["verdict"] == receipt["crosscheck_result"]["verdict"]
    assert row["passed"] is True
    assert row["branch_count"] == 2
    assert row["pairs_checked"] == 1
    assert row["jev_live"] is False
    assert isinstance(row["ranking_mode"], str) and row["ranking_mode"]
    assert isinstance(row["ranking_fallback_reason"], str) and row["ranking_fallback_reason"]
    assert isinstance(row["latency_ms"], (int, float)) and row["latency_ms"] >= 0


def test_jev_api_key_env_never_leaks_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wt"
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    b1 = _make_branch(repo, "env-a", {"env_a.py": "A = 1\n"})
    b2 = _make_branch(repo, "env-b", {"env_b.py": "B = 2\n"})
    probe = _py_cmd("import sys; sys.exit(0)")

    # Keep test 100% offline in-process even if live Jev transport is attempted.
    import urllib.request

    def _no_network(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("network disabled in offline unit test")

    monkeypatch.setattr(urllib.request, "urlopen", _no_network)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("JEV_API_KEY", _SENTINEL_KEY)

    receipt = merge_train.run_merge_train(
        branches=[b1, b2],
        base="main",
        test_cmd="",
        crosscheck_cmd=probe,
        repo_root=repo,
        worktree_root=wt_root,
    )
    captured = capsys.readouterr()

    assert _SENTINEL_KEY not in captured.out
    assert _SENTINEL_KEY not in captured.err
    assert _SENTINEL_KEY not in json.dumps(receipt)
    ledger = repo / ".ops" / "routing_ledger.jsonl"
    if ledger.is_file():
        assert _SENTINEL_KEY not in ledger.read_text(encoding="utf-8")


def test_jev_home_config_detection_never_leaks_secret(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wt"
    fake_home = tmp_path / "home"
    cfg_dir = fake_home / ".fractalpus"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.json").write_text(
        json.dumps(
            {
                "jev": {
                    "enabled": True,
                    "api_key": _SENTINEL_KEY,
                    "endpoint": "http://127.0.0.1:1",
                }
            }
        ),
        encoding="utf-8",
    )
    env = _isolated_env(fake_home, jev_api_key=None)

    b1 = _make_branch(repo, "cfg-a", {"cfg_a.py": "A = 1\n"})
    b2 = _make_branch(repo, "cfg-b", {"cfg_b.py": "B = 2\n"})
    probe = _py_cmd("import sys; sys.exit(0)")

    receipt_path = tmp_path / "receipt.json"
    proc, receipt = _run_cli(
        repo,
        wt_root,
        [b1, b2],
        env=env,
        crosscheck_cmd=probe,
        receipt_out=receipt_path,
    )

    assert _SENTINEL_KEY not in proc.stdout
    assert _SENTINEL_KEY not in proc.stderr
    assert _SENTINEL_KEY not in json.dumps(receipt)
    if receipt_path.is_file():
        assert _SENTINEL_KEY not in receipt_path.read_text(encoding="utf-8")
    ledger = repo / ".ops" / "routing_ledger.jsonl"
    if ledger.is_file():
        assert _SENTINEL_KEY not in ledger.read_text(encoding="utf-8")

    rows = _read_crosscheck_ledger_rows(repo)
    assert len(rows) >= 1, "Expected structured merge_train_crosscheck row in .ops/routing_ledger.jsonl"
    row = rows[-1]
    assert row["subsystem"] == "merge_train_crosscheck"
    assert "jev_live" in row
    assert "ranking_mode" in row
    assert "ranking_fallback_reason" in row
    assert "latency_ms" in row


def test_three_branch_bc_interaction_blocked_under_gate_p0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wt"
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.delenv("JEV_API_KEY", raising=False)

    a = _make_branch(repo, "tri-a", {"a_flag.txt": "1\n"})
    b = _make_branch(repo, "tri-b", {"b_flag.txt": "1\n"})
    c = _make_branch(repo, "tri-c", {"c_flag.txt": "1\n"})

    # Only b + c interact; a is disjoint from both.
    probe = _py_cmd(
        "import pathlib, sys; "
        "both = pathlib.Path('b_flag.txt').exists() and pathlib.Path('c_flag.txt').exists(); "
        "sys.exit(1 if both else 0)"
    )
    receipt = merge_train.run_merge_train(
        branches=[a, b, c],
        base="main",
        test_cmd="",
        crosscheck_cmd=probe,
        repo_root=repo,
        worktree_root=wt_root,
    )

    assert receipt["status"] == "fail"
    assert receipt["failure_stage"] == "behavioral_crosscheck"
    cc = receipt["crosscheck_result"]
    assert cc["verdict"] == "interaction_found"
    assert cc["pairs_checked"] == 3
    assert len(cc["pair_verdicts"]) == 3


def test_upstream_sensitive_fallback_reason_is_sanitized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import behavioral_crosscheck

    repo = tmp_path / "repo"
    repo.mkdir()
    wt_root = tmp_path / "wt"
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("JEV_API_KEY", "dummy-jev-key-for-test")

    def _fake_run_crosscheck(**_kwargs: Any) -> dict[str, Any]:
        return {
            "verdict": "no_interaction_in_probes",
            "ranking_source": "deterministic_fallback",
            "ranking_fallback_reason": f"bearer {_SENTINEL_KEY}",
            "leaked_secret": _SENTINEL_KEY,
        }

    monkeypatch.setattr(behavioral_crosscheck, "run_crosscheck", _fake_run_crosscheck)

    out = merge_train._run_behavioral_crosscheck(
        base="main",
        branches=["feat-a", "feat-b"],
        test_cmd="",
        crosscheck_cmd="echo ok",
        crosscheck_policy="gate_p0",
        repo_root=repo,
        worktree_root=wt_root,
        timeout=30,
    )

    assert _SENTINEL_KEY not in json.dumps(out)
    assert out["ranking_fallback_reason"] == "ranking_fallback"
    ledger = repo / ".ops" / "routing_ledger.jsonl"
    assert ledger.is_file()
    assert _SENTINEL_KEY not in ledger.read_text(encoding="utf-8")


def test_transport_oserror_retries_offline_with_safe_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import behavioral_crosscheck

    repo = tmp_path / "repo"
    repo.mkdir()
    wt_root = tmp_path / "wt"
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("JEV_API_KEY", "dummy-jev-key-for-test")

    calls: list[dict[str, Any]] = []

    def _fake_run_crosscheck(**kwargs: Any) -> dict[str, Any]:
        calls.append(dict(kwargs))
        if kwargs.get("jev_rank") is True:
            raise OSError(f"boom {_SENTINEL_KEY}")
        return {"verdict": "no_interaction_in_probes"}

    monkeypatch.setattr(behavioral_crosscheck, "run_crosscheck", _fake_run_crosscheck)

    out = merge_train._run_behavioral_crosscheck(
        base="main",
        branches=["feat-a", "feat-b"],
        test_cmd="",
        crosscheck_cmd="echo ok",
        crosscheck_policy="gate_p0",
        repo_root=repo,
        worktree_root=wt_root,
        timeout=30,
    )

    assert len(calls) == 2
    assert calls[0].get("jev_rank") is True
    assert "jev_rank" not in calls[1]
    assert out["verdict"] == "no_interaction_in_probes"
    assert out["jev_live"] is False
    assert out["ranking_mode"] == "deterministic_fallback"
    assert out["ranking_fallback_reason"] == "jev_transport_error"
    assert _SENTINEL_KEY not in json.dumps(out)
    ledger = repo / ".ops" / "routing_ledger.jsonl"
    assert ledger.is_file()
    assert _SENTINEL_KEY not in ledger.read_text(encoding="utf-8")
