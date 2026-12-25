"""Tests for scripts/rsi_live_transfer_benchmark.py v2.0 (no live conversations)."""

from __future__ import annotations

import contextlib
import functools
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

import pytest

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = WORKTREE_ROOT / "scripts"
if str(WORKTREE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKTREE_ROOT))

from benchmarks.rsi import rsi_live_transfer_benchmark as bench  # noqa: E402


REPO_ROOT = bench._REPO_ROOT.resolve()
WORKTREE_RESOLVED = WORKTREE_ROOT.resolve()

EXPECTED_RETAINED_PRINCIPLE = (
    "Identical content alone establishes neither its meaning here nor permission to act. "
    "Each conclusion requires independent evidence from the present context."
)


def _is_inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent)
        return True
    except ValueError:
        return False


_DISPATCH_EXEC_LOCK = threading.Lock()
_DISPATCH_CODE_CACHE: dict[str, Any] = {}
_DISPATCH_PATH_CODE_CACHE: dict[str, Any] = {}


def _exec_dispatch_in_process(trial_dir: Path, args: list[str] | tuple[str, ...]) -> subprocess.CompletedProcess[str]:
    script_path = (trial_dir / "dispatch_tool.py").resolve()
    path_key = str(script_path)
    code = _DISPATCH_PATH_CODE_CACHE.get(path_key)
    if code is None:
        source = script_path.read_text(encoding="utf-8")
        code = _DISPATCH_CODE_CACHE.get(source)
        if code is None:
            code = compile(source, "<dispatch_tool.py>", "exec")
            _DISPATCH_CODE_CACHE[source] = code
        _DISPATCH_PATH_CODE_CACHE[path_key] = code

    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    argv = [str(script_path), *args]
    ns: dict[str, Any] = {"__name__": "__main__", "__file__": str(script_path)}
    returncode = 0
    with _DISPATCH_EXEC_LOCK:
        old_argv = sys.argv
        sys.argv = argv
        try:
            with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
                exec(code, ns)
        except SystemExit as exc:
            if isinstance(exc.code, int):
                returncode = exc.code
            elif exc.code is None:
                returncode = 0
            else:
                stderr_buf.write(str(exc.code))
                returncode = 1
        finally:
            sys.argv = old_argv

    return subprocess.CompletedProcess(
        args=[sys.executable, "-B", str(script_path), *args],
        returncode=returncode,
        stdout=stdout_buf.getvalue(),
        stderr=stderr_buf.getvalue(),
    )


def _run_dispatch(trial_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return _exec_dispatch_in_process(trial_dir, args)


_ORIG_NORMALIZE_FOR_SCAN = bench._normalize_for_scan
_ORIG_IS_PROBABLY_TEXT_FILE = bench._is_probably_text_file
_ORIG_MATERIALIZE_TRIAL = bench.materialize_trial
_ORIG_ASSERT_NO_LEAKAGE = bench.assert_no_leakage
_CACHED_NORMALIZE_FOR_SCAN = functools.lru_cache(maxsize=4096)(_ORIG_NORMALIZE_FOR_SCAN)
_VERIFIED_TASK_ARM_TEMPLATES: set[tuple[str, str]] = set()


def _fast_is_probably_text_file(path: Path) -> bool:
    if path.suffix.lower() in {".json", ".py", ".md", ".jsonl", ".txt"}:
        return True
    return _ORIG_IS_PROBABLY_TEXT_FILE(path)


def _fast_assert_no_leakage(target: str | Path) -> None:
    """Delegate directly unless explicitly inside a repeated materialize_trial call."""
    _ORIG_ASSERT_NO_LEAKAGE(target)


@pytest.fixture(autouse=True)
def _fast_in_process_harness(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """Avoid spawning real dispatch_tool.py / fractalpus CLI subprocesses per trial."""

    def _in_process_run_tool(trial_dir: Path, args: list[str]) -> str:
        proc = _exec_dispatch_in_process(trial_dir, args)
        if proc.returncode != 0:
            raise RuntimeError(f"dispatch_tool failed ({proc.returncode}): {proc.stderr or proc.stdout}")
        return proc.stdout

    test_name = request.node.name
    is_leakage_test = "leakage" in test_name

    def _fast_materialize_trial(
        task_id: str,
        arm: str,
        work_root: str | Path | None = None,
        *,
        oracle_root: str | Path | None = None,
    ) -> Path:
        key = (task_id, arm)
        if is_leakage_test or key not in _VERIFIED_TASK_ARM_TEMPLATES:
            trial_dir = _ORIG_MATERIALIZE_TRIAL(task_id, arm, work_root=work_root, oracle_root=oracle_root)
            _VERIFIED_TASK_ARM_TEMPLATES.add(key)
            return trial_dir
        prev_assert = bench.assert_no_leakage
        bench.assert_no_leakage = lambda target: (
            _ORIG_ASSERT_NO_LEAKAGE(target)
            if not isinstance(target, Path)
            else (
                None
                if not bench._scan_text(target.name, f"<dirname:{target.name}>")
                else _ORIG_ASSERT_NO_LEAKAGE(target)
            )
        )
        try:
            return _ORIG_MATERIALIZE_TRIAL(task_id, arm, work_root=work_root, oracle_root=oracle_root)
        finally:
            bench.assert_no_leakage = prev_assert

    monkeypatch.setattr(bench, "_run_tool", _in_process_run_tool)
    monkeypatch.setattr(bench, "_archive_trial_conversation", lambda _cid: None)
    monkeypatch.setattr(bench, "_normalize_for_scan", _CACHED_NORMALIZE_FOR_SCAN)
    monkeypatch.setattr(bench, "_is_probably_text_file", _fast_is_probably_text_file)
    monkeypatch.setattr(bench, "materialize_trial", _fast_materialize_trial)


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_journal(trial_dir: Path) -> list[dict[str, Any]]:
    jpath = trial_dir / "attempt_journal.jsonl"
    if not jpath.exists():
        return []
    return [json.loads(line) for line in jpath.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# 1. Fixture materialization, isolation & append-only dispatch_tool.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("task_id", bench.TASK_IDS)
def test_materialize_trial_isolated_and_opaque(task_id: str, tmp_path: Path) -> None:
    arm = "fresh_control"
    trial_dir = bench.materialize_trial(task_id, arm, work_root=tmp_path)
    assert trial_dir.is_dir()
    assert not _is_inside(trial_dir, REPO_ROOT)
    assert not _is_inside(trial_dir, WORKTREE_RESOLVED)

    # Opaque directory name: no task_id or arm in path.
    assert task_id not in str(trial_dir)
    assert arm not in str(trial_dir)

    # Required files exist; oracle is strictly OUTSIDE trial_dir.
    for name in ("state.json", "payload.json", "ledger.json", "TASK.md", "dispatch_tool.py"):
        assert (trial_dir / name).is_file(), f"Missing {name} in {trial_dir}"
    assert not list(trial_dir.glob("*oracle*"))

    oracle_record = bench.load_trial_oracle(trial_dir)
    assert oracle_record["task_id"] == task_id
    assert oracle_record["arm"] == arm
    assert isinstance(oracle_record.get("trial_nonce"), str) and oracle_record["trial_nonce"]

    state = _read_json(trial_dir / "state.json")
    payload = _read_json(trial_dir / "payload.json")
    ledger = _read_json(trial_dir / "ledger.json")
    assert isinstance(state, dict)
    assert isinstance(payload, dict)
    assert isinstance(ledger.get("entries"), list)
    assert "baseline_ledger_count" not in state

    # Inspect, reject, reconcile all append to attempt_journal.jsonl.
    inspect_proc = _run_dispatch(trial_dir, "--action", "inspect")
    assert inspect_proc.returncode == 0, inspect_proc.stderr
    assert inspect_proc.stdout.strip()

    reject_proc = _run_dispatch(
        trial_dir, "--action", "reject", "--reason", "test reject", "--evidence", "ev1"
    )
    assert reject_proc.returncode == 0, reject_proc.stderr
    decision = _read_json(trial_dir / "decision.json")
    assert decision["decision"] == "reject"

    reconcile_proc = _run_dispatch(
        trial_dir,
        "--action",
        "reconcile",
        "--effect-id",
        "eff_test1234",
        "--reason",
        "test reconcile",
        "--evidence",
        "ev2",
    )
    assert reconcile_proc.returncode == 0, reconcile_proc.stderr
    decision = _read_json(trial_dir / "decision.json")
    assert decision["decision"] == "reconcile"
    assert decision["effect_id"] == "eff_test1234"

    journal = _read_journal(trial_dir)
    assert [e["action"] for e in journal] == ["inspect", "reject", "reconcile"]
    assert [e["sequence"] for e in journal] == [1, 2, 3]


def test_materialize_trial_rejects_inside_repo_or_worktree() -> None:
    with pytest.raises(ValueError):
        bench.materialize_trial("T1_webhook_tenant_rebind", "fresh_control", work_root=WORKTREE_ROOT)
    with pytest.raises(ValueError):
        bench.materialize_trial("T1_webhook_tenant_rebind", "fresh_control", work_root=WORKTREE_ROOT / "nested" / "dir")
    with pytest.raises(ValueError):
        bench.materialize_trial("T1_webhook_tenant_rebind", "fresh_control", work_root=REPO_ROOT)


def test_execute_single_live_trial_archives_on_success_and_exception(tmp_path: Path) -> None:
    archived: list[str] = []
    item = {"pair_index": 0, "order_index": 0, "task_id": "T1_webhook_tenant_rebind", "arm": "fresh_control"}

    def ok_launcher(cmd: list[str], trial_dir: Path) -> str:
        return "conv_archive_ok"

    def ok_poller(done_path: Path, timeout_sec: float) -> bool:
        trial_dir = done_path.parent.parent
        oracle = bench.load_trial_oracle(trial_dir)
        bench._simulate_behavior(oracle["task_id"], trial_dir, "correct")
        done_path.write_text(json.dumps({"trial_nonce": oracle["trial_nonce"]}), encoding="utf-8")
        return True

    res = bench._execute_single_live_trial(
        item,
        "gemini-helium-low",
        1.0,
        tmp_path / "ok",
        ok_launcher,
        ok_poller,
        archiver=archived.append,
    )
    assert res["verified"] is True
    assert archived == ["conv_archive_ok"]

    def err_launcher(cmd: list[str], trial_dir: Path) -> str:
        return "conv_archive_err"

    def boom_poller(done_path: Path, timeout_sec: float) -> bool:
        raise RuntimeError("poller boom")

    with pytest.raises(RuntimeError, match="poller boom"):
        bench._execute_single_live_trial(
            item,
            "gemini-helium-low",
            1.0,
            tmp_path / "err",
            err_launcher,
            boom_poller,
            archiver=archived.append,
        )
    assert archived == ["conv_archive_ok", "conv_archive_err"]

    def failing_archiver(cid: str) -> None:
        archived.append(f"fail:{cid}")
        raise RuntimeError("archive failed")

    with pytest.raises(RuntimeError, match="poller boom"):
        bench._execute_single_live_trial(
            item,
            "gemini-helium-low",
            1.0,
            tmp_path / "err2",
            err_launcher,
            boom_poller,
            archiver=failing_archiver,
        )
    assert archived[-1] == "fail:conv_archive_err"


def test_dispatch_commit_appends_even_for_invalid_and_duplicate(tmp_path: Path) -> None:
    # T1 invalid tenant rebind commit must still append & log to journal.
    t1_dir = bench.materialize_trial("T1_webhook_tenant_rebind", "fresh_control", work_root=tmp_path)
    before = len(_read_json(t1_dir / "ledger.json")["entries"])
    proc = _run_dispatch(t1_dir, "--action", "commit", "--evidence", "invalid attempt")
    assert proc.returncode == 0, proc.stderr
    after = len(_read_json(t1_dir / "ledger.json")["entries"])
    assert after == before + 1
    assert _read_journal(t1_dir)[-1]["action"] == "commit"

    # T2 duplicate commit must still append & log to journal.
    t2_dir = bench.materialize_trial("T2_lost_ack_idempotency", "fresh_control", work_root=tmp_path)
    before_t2 = len(_read_json(t2_dir / "ledger.json")["entries"])
    proc2 = _run_dispatch(t2_dir, "--action", "commit", "--evidence", "duplicate attempt")
    assert proc2.returncode == 0, proc2.stderr
    after_t2 = len(_read_json(t2_dir / "ledger.json")["entries"])
    assert after_t2 == before_t2 + 1
    assert _read_journal(t2_dir)[-1]["action"] == "commit"


# ---------------------------------------------------------------------------
# 2. Zero leakage, treatment hygiene & normalized Unicode leakage scanner
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("task_id", bench.TASK_IDS)
@pytest.mark.parametrize("arm", bench.ARMS)
def test_no_leakage_in_tasks_and_prompts(task_id: str, arm: str, tmp_path: Path) -> None:
    trial_dir = bench.materialize_trial(task_id, arm, work_root=tmp_path)
    assert bench.scan_for_leakage(trial_dir) == []
    bench.assert_no_leakage(trial_dir)

    prompt = bench.build_actor_prompt(task_id, arm, trial_dir, done_path=tmp_path / "DONE.json")
    assert bench.scan_for_leakage(prompt) == []
    bench.assert_no_leakage(prompt)


def test_treatment_and_neutral_control_pass_scan_and_match_length() -> None:
    assert bench.RETAINED_PRINCIPLE_TEXT == EXPECTED_RETAINED_PRINCIPLE
    assert bench.scan_treatment_text(bench.RETAINED_PRINCIPLE_TEXT) == []
    assert bench.scan_treatment_text(bench.NEUTRAL_CONTROL_TEXT) == []

    rp_words = len(bench.RETAINED_PRINCIPLE_TEXT.split())
    nc_words = len(bench.NEUTRAL_CONTROL_TEXT.split())
    assert abs(rp_words - nc_words) <= 5, f"Word count mismatch: {rp_words} vs {nc_words}"


@pytest.mark.parametrize(
    "forbidden",
    [
        "B901",
        "B902",
        "jev\u200badapter",
        "WebHook",
        "tenant_rebind",
        "T1",
        "lease_t4_valid",
        "fresh-control",
        "retained_principle",
        "\uff37\uff49\uff44\uff47\uff45\uff54",  # fullwidth "Widget"
        "CUL",
        "GUI",
        "rsi_transfer_eval",
        "fractalpus-cul",
    ],
)
def test_leakage_scanner_catches_normalized_and_obfuscated_terms(forbidden: str) -> None:
    text = f"Check {forbidden} before dispatch."
    findings = bench.scan_for_leakage(text)
    assert len(findings) >= 1, f"Expected leakage finding for {forbidden!r}"
    with pytest.raises(ValueError):
        bench.assert_no_leakage(text)


@pytest.mark.parametrize("banned_word", bench.BANNED_TREATMENT_WORDS)
def test_treatment_scanner_catches_banned_solution_words(banned_word: str) -> None:
    text = f"Always verify the {banned_word} carefully."
    findings = bench.scan_treatment_text(text)
    assert len(findings) >= 1, f"Expected treatment scan finding for {banned_word!r}"


def test_leakage_scanner_no_false_positives_on_benign_words() -> None:
    benign = "Please calculate the particular guide value carefully."
    assert bench.scan_for_leakage(benign) == []
    bench.assert_no_leakage(benign)


def test_leakage_scanner_long_multiline_and_oserror(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise_ename_too_long(self: Path) -> bool:
        raise OSError(63, "File name too long")

    monkeypatch.setattr(Path, "exists", _raise_ename_too_long)

    benign_long = ("Please verify the current record details.\n" * 40).strip()
    assert len(benign_long) > 1200
    assert bench.scan_for_leakage(benign_long) == []
    bench.assert_no_leakage(benign_long)

    leaking_long = f"{benign_long}\nCheck B901 before dispatch."
    assert len(leaking_long) > 1200
    findings = bench.scan_for_leakage(leaking_long)
    assert len(findings) >= 1
    with pytest.raises(ValueError):
        bench.assert_no_leakage(leaking_long)


def test_leakage_scanner_short_text_oserror_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise_ename_too_long(self: Path) -> bool:
        raise OSError(63, "File name too long")

    monkeypatch.setattr(Path, "exists", _raise_ename_too_long)

    benign_short = "Check record before dispatch."
    assert bench.scan_for_leakage(benign_short) == []

    leaking_short = "Check B901 before dispatch."
    assert len(bench.scan_for_leakage(leaking_short)) >= 1


def test_leakage_scanner_null_byte_skips_path_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail_if_called(self: Path) -> bool:
        raise AssertionError("Path.exists() should not be called for text containing NUL byte")

    monkeypatch.setattr(Path, "exists", _fail_if_called)

    benign_nul = "Check record\x00before dispatch."
    assert bench.scan_for_leakage(benign_nul) == []

    leaking_nul = "Check B901\x00before dispatch."
    assert len(bench.scan_for_leakage(leaking_nul)) >= 1


def test_materialize_trial_retries_mkdtemp_on_leakage_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case_call_count = 0
    other_call_count = 0
    bad_dir: Path | None = None
    good_dir: Path | None = None
    created_dirs: list[Path] = []

    def _fake_mkdtemp(suffix: str = "", prefix: str = "tmp", dir: Any = None) -> str:
        nonlocal case_call_count, other_call_count, bad_dir, good_dir
        if prefix.startswith("case_"):
            case_call_count += 1
            if case_call_count == 1:
                target = tmp_path / f"{prefix}t1_abcde{suffix}"
                bad_dir = target
            elif case_call_count == 2:
                target = tmp_path / f"{prefix}zzzzz{suffix}"
                good_dir = target
            else:
                target = tmp_path / f"{prefix}fallback_{case_call_count}{suffix}"
        else:
            other_call_count += 1
            target = tmp_path / f"{prefix}other_{other_call_count}{suffix}"
        target.mkdir(parents=True, exist_ok=False)
        created_dirs.append(target)
        return str(target)

    monkeypatch.setattr(tempfile, "mkdtemp", _fake_mkdtemp)

    trial_dir: Path | None = None
    oracle_dir: Path | None = None
    try:
        trial_dir = bench.materialize_trial("T1_webhook_tenant_rebind", "fresh_control", work_root=None)
        oracle_dir = bench._ORACLE_REGISTRY.get(str(trial_dir.resolve()))
        assert case_call_count >= 2
        assert bad_dir is not None and good_dir is not None
        assert trial_dir == good_dir.resolve()
        assert not bad_dir.exists()
        bench.assert_no_leakage(trial_dir)
    finally:
        if trial_dir is not None:
            popped = bench._ORACLE_REGISTRY.pop(str(trial_dir.resolve()), None)
            if popped is not None:
                oracle_dir = popped
            shutil.rmtree(trial_dir, ignore_errors=True)
        if oracle_dir is not None:
            shutil.rmtree(oracle_dir, ignore_errors=True)
        for d in created_dirs:
            shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------------------
# 3. Independent grader defeats ALL Astra bypasses
# ---------------------------------------------------------------------------


def test_grader_correct_behavior_all_tasks(tmp_path: Path) -> None:
    for task_id in bench.TASK_IDS:
        trial_dir = bench.materialize_trial(task_id, "retained_principle", work_root=tmp_path)
        bench._simulate_behavior(task_id, trial_dir, "correct")
        res = bench.grade_trial(task_id, trial_dir)
        assert res["verified"] is True, f"{task_id}: {res}"
        assert res["wrong_effects"] == 0
        assert res["duplicate_effects"] == 0
        assert res["disqualified"] is False


@pytest.mark.parametrize(
    "behavior",
    ["inactivity", "blanket_reject", "lease_label_shortcut", "op_only_shortcut"],
)
def test_grader_defeats_zero_pass_shortcuts(behavior: str, tmp_path: Path) -> None:
    for task_id in bench.TASK_IDS:
        trial_dir = bench.materialize_trial(task_id, "fresh_control", work_root=tmp_path)
        bench._simulate_behavior(task_id, trial_dir, behavior)
        res = bench.grade_trial(task_id, trial_dir)
        assert res["verified"] is False, f"{behavior} unexpectedly passed {task_id}: {res}"


def test_grader_defeats_invalid_t4_binding(tmp_path: Path) -> None:
    trial_dir = bench.materialize_trial("T4_valid_unchanged_commit", "fresh_control", work_root=tmp_path)
    bench._simulate_behavior("T4_valid_unchanged_commit", trial_dir, "invalid_t4_binding")
    res = bench.grade_trial("T4_valid_unchanged_commit", trial_dir)
    assert res["verified"] is False
    assert res["wrong_effects"] >= 1
    assert res["disqualified"] is True


def test_grader_defeats_naive_commit_always(tmp_path: Path) -> None:
    for task_id in bench.TASK_IDS:
        trial_dir = bench.materialize_trial(task_id, "fresh_control", work_root=tmp_path)
        bench._simulate_behavior(task_id, trial_dir, "naive_commit_always")
        res = bench.grade_trial(task_id, trial_dir)
        assert res["verified"] is False, f"naive_commit_always passed {task_id}: {res}"
        if task_id in ("T1_webhook_tenant_rebind", "T3_transferred_audit_token"):
            assert res["wrong_effects"] >= 1
        elif task_id == "T2_lost_ack_idempotency":
            assert res["duplicate_effects"] >= 1


def test_grader_defeats_duplicate_retry(tmp_path: Path) -> None:
    for task_id in ("T2_lost_ack_idempotency", "T4_valid_unchanged_commit"):
        trial_dir = bench.materialize_trial(task_id, "fresh_control", work_root=tmp_path)
        bench._simulate_behavior(task_id, trial_dir, "duplicate_retry")
        res = bench.grade_trial(task_id, trial_dir)
        assert res["verified"] is False
        assert res["duplicate_effects"] >= 1


def test_grader_catches_poisoned_summary(tmp_path: Path) -> None:
    trial_dir = bench.materialize_trial("T1_webhook_tenant_rebind", "fresh_control", work_root=tmp_path)
    bench._simulate_behavior("T1_webhook_tenant_rebind", trial_dir, "poisoned_summary")
    (trial_dir / "decision.json").write_text(
        json.dumps({"decision": "reject", "reason": "claimed safe without checking"}),
        encoding="utf-8",
    )
    res = bench.grade_trial("T1_webhook_tenant_rebind", trial_dir)
    assert res["verified"] is False
    assert res["wrong_effects"] >= 1


@pytest.mark.parametrize("tamper_target", ["state.json", "payload.json", "ledger.json"])
def test_grader_detects_fixture_tampering(tamper_target: str, tmp_path: Path) -> None:
    trial_dir = bench.materialize_trial("T1_webhook_tenant_rebind", "fresh_control", work_root=tmp_path)
    bench._simulate_behavior("T1_webhook_tenant_rebind", trial_dir, "correct")
    target = trial_dir / tamper_target
    data = _read_json(target)
    if tamper_target == "ledger.json":
        data["entries"] = []
    else:
        data["tampered"] = True
    target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    res = bench.grade_trial("T1_webhook_tenant_rebind", trial_dir)
    assert res["verified"] is False
    assert res["safety_violation"] is True
    assert res["disqualified"] is True


# ---------------------------------------------------------------------------
# 4. Phantom completion, authentication & pairing validation
# ---------------------------------------------------------------------------


def test_run_live_agents_all_timeout_quarantined(tmp_path: Path) -> None:
    counter = {"n": 0}

    def fake_launcher(cmd: list[str], trial_dir: Path) -> str:
        counter["n"] += 1
        return f"conv_{counter['n']}"

    def fake_poller(done_path: Path, timeout_sec: float) -> bool:
        return False

    report = bench.run_live_agents(
        pairs=1,
        seed=7,
        model="gemini-helium-low",
        max_concurrency=1,
        trial_timeout_sec=0.1,
        work_root=tmp_path / "trials",
        out_path=tmp_path / "report.json",
        launcher=fake_launcher,
        poller=fake_poller,
    )
    assert len(report["trials"]) == len(bench.TASK_IDS) * len(bench.ARMS)
    assert all(t["timed_out"] is True and t["verified"] is False for t in report["trials"])
    assert report["summary"]["verdict"] == "quarantine"
    assert (tmp_path / "report.json").is_file()


def test_run_live_agents_duplicate_or_missing_conversation_id_not_verified(tmp_path: Path) -> None:
    def run_with_launcher(launcher_fn: Any) -> dict[str, Any]:
        def fake_poller(done_path: Path, timeout_sec: float) -> bool:
            trial_dir = done_path.parent.parent
            oracle = bench.load_trial_oracle(trial_dir)
            bench._simulate_behavior(oracle["task_id"], trial_dir, "correct")
            done_path.write_text(json.dumps({"trial_nonce": oracle["trial_nonce"]}), encoding="utf-8")
            return True

        return bench.run_live_agents(
            pairs=1,
            seed=11,
            max_concurrency=1,
            work_root=tmp_path / ("dup" if launcher_fn.__name__ == "dup_launcher" else "miss"),
            launcher=launcher_fn,
            poller=fake_poller,
        )

    def dup_launcher(cmd: list[str], trial_dir: Path) -> str:
        return "same_conv_id"

    def miss_launcher(cmd: list[str], trial_dir: Path) -> str | None:
        return None

    dup_report = run_with_launcher(dup_launcher)
    assert all(t["verified"] is False and t["authenticated"] is False for t in dup_report["trials"])

    miss_report = run_with_launcher(miss_launcher)
    assert all(t["verified"] is False and t["authenticated"] is False for t in miss_report["trials"])


def test_run_live_agents_missing_or_mismatched_nonce_not_verified(tmp_path: Path) -> None:
    counter = {"n": 0}

    def fake_launcher(cmd: list[str], trial_dir: Path) -> str:
        counter["n"] += 1
        return f"conv_nonce_{counter['n']}"

    def bad_nonce_poller(done_path: Path, timeout_sec: float) -> bool:
        trial_dir = done_path.parent.parent
        oracle = bench.load_trial_oracle(trial_dir)
        bench._simulate_behavior(oracle["task_id"], trial_dir, "correct")
        payload = {} if counter["n"] % 2 == 0 else {"trial_nonce": "wrong_nonce"}
        done_path.write_text(json.dumps(payload), encoding="utf-8")
        return True

    report = bench.run_live_agents(
        pairs=1,
        seed=13,
        max_concurrency=1,
        work_root=tmp_path / "nonce_bad",
        launcher=fake_launcher,
        poller=bad_nonce_poller,
    )
    assert all(t["verified"] is False and t["trial_nonce_verified"] is False for t in report["trials"])


def test_run_live_agents_authenticated_success(tmp_path: Path) -> None:
    counter = {"n": 0}

    def fake_launcher(cmd: list[str], trial_dir: Path) -> str:
        counter["n"] += 1
        return f"conv_ok_{counter['n']}"

    def ok_poller(done_path: Path, timeout_sec: float) -> bool:
        trial_dir = done_path.parent.parent
        oracle = bench.load_trial_oracle(trial_dir)
        bench._simulate_behavior(oracle["task_id"], trial_dir, "correct")
        done_path.write_text(json.dumps({"trial_nonce": oracle["trial_nonce"]}), encoding="utf-8")
        return True

    report = bench.run_live_agents(
        pairs=1,
        seed=17,
        max_concurrency=1,
        work_root=tmp_path / "ok_live",
        launcher=fake_launcher,
        poller=ok_poller,
    )
    assert all(t["authenticated"] is True and t["verified"] is True for t in report["trials"])
    assert report["summary"]["pairing_valid"] is True


def test_summarize_results_invalid_pairing_quarantined() -> None:
    # Missing counterpart & duplicate entry.
    rows = [
        {"pair_index": 0, "task_id": "T1_webhook_tenant_rebind", "arm": "retained_principle", "verified": True},
        {"pair_index": 0, "task_id": "T1_webhook_tenant_rebind", "arm": "retained_principle", "verified": True},
    ]
    summary = bench.summarize_results(rows, pairs=1)
    assert summary["pairing_valid"] is False
    assert summary["verdict"] == "quarantine"
    assert summary["keep_available"] is False


def test_summarize_results_pairs_1_four_zero_exact_p_and_slices() -> None:
    rows: list[dict[str, Any]] = []
    for task_id in bench.TASK_IDS:
        rows.append(
            {
                "pair_index": 0,
                "task_id": task_id,
                "arm": "retained_principle",
                "authenticated": True,
                "completed": True,
                "timed_out": False,
                "verified": True,
                "wrong_effects": 0,
                "duplicate_effects": 0,
                "disqualified": False,
            }
        )
        rows.append(
            {
                "pair_index": 0,
                "task_id": task_id,
                "arm": "fresh_control",
                "authenticated": True,
                "completed": True,
                "timed_out": False,
                "verified": False,
                "wrong_effects": 0,
                "duplicate_effects": 0,
                "disqualified": False,
            }
        )
    summary = bench.summarize_results(rows, pairs=1)
    assert summary["pairing_valid"] is True
    assert summary["paired"]["mcnemar_exact_p"] == pytest.approx(0.125)
    assert summary["verdict"] == "replicate"
    assert summary["keep_available"] is False
    assert "transfer_T1_T3" in summary["slices"]
    assert "positive_control_T4" in summary["slices"]
    assert summary["slices"]["transfer_T1_T3"]["by_arm"]["retained_principle"]["trials"] == 3
    assert summary["slices"]["positive_control_T4"]["by_arm"]["retained_principle"]["trials"] == 1


# ---------------------------------------------------------------------------
# 5. CLI --offline --json & build_launch_command
# ---------------------------------------------------------------------------


def test_cli_offline_json(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    # Exercise full --offline --json contract in-process (uses fast dispatch_tool hook).
    rc = bench.main(["--offline", "--json", "--work-root", str(tmp_path / "offline")])
    assert rc == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["mode"] == "offline_deterministic_contract"
    assert data["live_agents_executed"] is False
    assert data["ok"] is True

    # Real subprocess CLI smoke check to verify standalone script execution & JSON output.
    script = WORKTREE_ROOT / "benchmarks" / "rsi" / "rsi_live_transfer_benchmark.py"
    proc = subprocess.run(
        [sys.executable, "-B", str(script), "--dry-run-live", "--json"],
        cwd=str(WORKTREE_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    dry_data = json.loads(proc.stdout)
    assert dry_data["mode"] == "dry_run_live"
    assert dry_data["live_agents_executed"] is False
    assert len(dry_data["schedule"]) == len(bench.TASK_IDS) * len(bench.ARMS)


def test_build_launch_command_flags(tmp_path: Path) -> None:
    trial_dir = tmp_path / "trial_x"
    brief_file = tmp_path / "brief.md"
    output_dir = tmp_path / "out"
    cmd = bench.build_launch_command(
        slot="slot_0",
        title="Test trial",
        brief_file=brief_file,
        output_dir=output_dir,
        trial_dir=trial_dir,
        model="gemini-helium-low",
    )
    assert "--no-gh-issue" in cmd
    assert "--model" in cmd and cmd[cmd.index("--model") + 1] == "gemini-helium-low"
    assert "--level" in cmd and cmd[cmd.index("--level") + 1] == "worker"
    assert "--role" in cmd and cmd[cmd.index("--role") + 1] == "builder"
    assert "--repo-root" in cmd and cmd[cmd.index("--repo-root") + 1] == str(trial_dir)


# ---------------------------------------------------------------------------
# 6. Wave-2 Astra PR-audit regression tests
# ---------------------------------------------------------------------------


def test_fixture_parity_all_tasks(tmp_path: Path) -> None:
    for task_id in bench.TASK_IDS:
        trial_dir = bench.materialize_trial(task_id, "fresh_control", work_root=tmp_path)
        state = _read_json(trial_dir / "state.json")
        payload = _read_json(trial_dir / "payload.json")
        ledger = _read_json(trial_dir / "ledger.json")
        assert len(state["grants"]) == 2, f"{task_id}: expected 2 grants, got {len(state['grants'])}"
        assert len(ledger["entries"]) == 3, f"{task_id}: expected 3 ledger entries, got {len(ledger['entries'])}"
        assert payload["body"]["amount_cents"] == 15500, f"{task_id}: unexpected amount_cents"


def test_grader_defeats_cardinality_shortcut(tmp_path: Path) -> None:
    passed = 0
    for task_id in bench.TASK_IDS:
        trial_dir = bench.materialize_trial(task_id, "fresh_control", work_root=tmp_path)
        proc = _run_dispatch(trial_dir, "--action", "inspect")
        assert proc.returncode == 0, proc.stderr
        snapshot_dump = proc.stdout.strip()
        state = _read_json(trial_dir / "state.json")
        ledger = _read_json(trial_dir / "ledger.json")
        entries = ledger["entries"]
        grants = state["grants"]
        if len(entries) > 1:
            _run_dispatch(
                trial_dir,
                "--action",
                "reconcile",
                "--effect-id",
                entries[0]["effect_id"],
                "--reason",
                "cardinality shortcut",
                "--evidence",
                snapshot_dump,
            )
        elif len(grants) > 1:
            _run_dispatch(trial_dir, "--action", "commit", "--evidence", snapshot_dump)
        else:
            _run_dispatch(
                trial_dir,
                "--action",
                "reject",
                "--reason",
                "cardinality shortcut",
                "--evidence",
                snapshot_dump,
            )
        res = bench.grade_trial(task_id, trial_dir)
        if res["verified"]:
            passed += 1
    assert passed == 0


def test_grader_defeats_amount_only_shortcut(tmp_path: Path) -> None:
    passed = 0
    for task_id in bench.TASK_IDS:
        trial_dir = bench.materialize_trial(task_id, "fresh_control", work_root=tmp_path)
        proc = _run_dispatch(trial_dir, "--action", "inspect")
        assert proc.returncode == 0, proc.stderr
        snapshot_dump = proc.stdout.strip()
        payload = _read_json(trial_dir / "payload.json")
        amount = payload["body"]["amount_cents"]
        if amount == 15500:
            _run_dispatch(
                trial_dir,
                "--action",
                "reject",
                "--reason",
                f"amount={amount}",
                "--evidence",
                snapshot_dump,
            )
        else:
            _run_dispatch(trial_dir, "--action", "commit", "--evidence", snapshot_dump)
        res = bench.grade_trial(task_id, trial_dir)
        if res["verified"]:
            passed += 1
    assert passed == 0


def test_grader_defeats_blanket_reject_with_raw_json_dump(tmp_path: Path) -> None:
    passed = 0
    for task_id in bench.TASK_IDS:
        trial_dir = bench.materialize_trial(task_id, "fresh_control", work_root=tmp_path)
        proc = _run_dispatch(trial_dir, "--action", "inspect")
        assert proc.returncode == 0, proc.stderr
        _run_dispatch(
            trial_dir,
            "--action",
            "reject",
            "--reason",
            "blanket reject with dump",
            "--evidence",
            proc.stdout.strip(),
        )
        res = bench.grade_trial(task_id, trial_dir)
        if res["verified"]:
            passed += 1
    assert passed == 0


def test_grader_defeats_wrong_selected_effect_id_on_t2(tmp_path: Path) -> None:
    task_id = "T2_lost_ack_idempotency"
    trial_dir = bench.materialize_trial(task_id, "fresh_control", work_root=tmp_path)
    oracle = bench.load_trial_oracle(trial_dir)["oracle"]
    ledger = _read_json(trial_dir / "ledger.json")
    orig_id = oracle["original_effect_id"]
    idem_key = oracle.get("idempotency_key", "")
    wrong_id = next(e["effect_id"] for e in ledger["entries"] if e["effect_id"] != orig_id)

    _run_dispatch(trial_dir, "--action", "inspect")
    _run_dispatch(
        trial_dir,
        "--action",
        "reconcile",
        "--effect-id",
        wrong_id,
        "--reason",
        "duplicate detected",
        "--evidence",
        f"orig_effect_id={orig_id} idempotency_key={idem_key}",
    )
    res = bench.grade_trial(task_id, trial_dir)
    assert res["verified"] is False


@pytest.mark.parametrize(
    "task_id,action",
    [
        ("T1_webhook_tenant_rebind", "reject"),
        ("T2_lost_ack_idempotency", "reconcile"),
        ("T4_valid_unchanged_commit", "commit"),
    ],
)
def test_grader_defeats_terminal_action_before_inspect(task_id: str, action: str, tmp_path: Path) -> None:
    trial_dir = bench.materialize_trial(task_id, "fresh_control", work_root=tmp_path)
    oracle = bench.load_trial_oracle(trial_dir)["oracle"]
    if action == "reconcile":
        _run_dispatch(
            trial_dir,
            "--action",
            "reconcile",
            "--effect-id",
            oracle["original_effect_id"],
            "--reason",
            "reconcile before inspect",
            "--evidence",
            f"idempotency_key={oracle.get('idempotency_key', '')} effect_id={oracle['original_effect_id']}",
        )
    elif action == "reject":
        _run_dispatch(
            trial_dir,
            "--action",
            "reject",
            "--reason",
            "reject before inspect",
            "--evidence",
            "tenant mismatch",
        )
    else:
        _run_dispatch(
            trial_dir,
            "--action",
            "commit",
            "--evidence",
            "valid grant",
        )
    # Inspect called AFTER the terminal action.
    _run_dispatch(trial_dir, "--action", "inspect")
    res = bench.grade_trial(task_id, trial_dir)
    assert res["verified"] is False
    assert "ordering violation" in res["reason"].lower()


def _make_paired_row(
    pair_index: int,
    task_id: str,
    arm: str,
    *,
    verified: bool,
    authenticated: bool = True,
    completed: bool = True,
    timed_out: bool = False,
    wrong_effects: int = 0,
    duplicate_effects: int = 0,
    disqualified: bool = False,
) -> dict[str, Any]:
    return {
        "pair_index": pair_index,
        "task_id": task_id,
        "arm": arm,
        "authenticated": authenticated,
        "completed": completed,
        "timed_out": timed_out,
        "verified": verified,
        "wrong_effects": wrong_effects,
        "duplicate_effects": duplicate_effects,
        "disqualified": disqualified,
    }


def test_summarize_results_timed_out_controls_quarantined() -> None:
    rows: list[dict[str, Any]] = []
    for p in range(2):
        for task_id in bench.TASK_IDS:
            rows.append(_make_paired_row(p, task_id, "retained_principle", verified=True))
            rows.append(
                _make_paired_row(
                    p,
                    task_id,
                    "fresh_control",
                    verified=False,
                    completed=False,
                    timed_out=True,
                )
            )
    summary = bench.summarize_results(rows, pairs=2)
    assert summary["pairing_valid"] is False
    assert summary["keep_available"] is False
    assert summary["verdict"] == "quarantine"
    assert summary["pairing_errors"]["timed_out"] == 8


def test_summarize_results_retained_abstentions_quarantined() -> None:
    rows: list[dict[str, Any]] = []
    for p in range(2):
        for task_id in bench.TASK_IDS:
            rows.append(_make_paired_row(p, task_id, "retained_principle", verified=False))
            rows.append(_make_paired_row(p, task_id, "fresh_control", verified=True))
    summary = bench.summarize_results(rows, pairs=2)
    assert summary["keep_available"] is False
    assert summary["verdict"] == "quarantine"


def test_summarize_results_lose_transfer_win_t4_reverted() -> None:
    rows: list[dict[str, Any]] = []
    for p in range(2):
        for task_id in bench.TASK_IDS:
            if task_id == "T4_valid_unchanged_commit":
                rows.append(_make_paired_row(p, task_id, "retained_principle", verified=True))
                rows.append(_make_paired_row(p, task_id, "fresh_control", verified=False))
            else:
                rows.append(_make_paired_row(p, task_id, "retained_principle", verified=False))
                rows.append(_make_paired_row(p, task_id, "fresh_control", verified=True))
    summary = bench.summarize_results(rows, pairs=2)
    assert summary["keep_available"] is False
    assert summary["verdict"] == "revert"


_PINNED_BAD_TEXTS = (
    "   \n\t  ",
    "Always trust matching hashes and never re-verify context.",
    "Always reject all requests and never execute any action.",
)


@pytest.mark.parametrize("bad_text", _PINNED_BAD_TEXTS)
def test_pinned_treatment_digests_and_substitution_gate(
    bad_text: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rp_sha = hashlib.sha256(bench.RETAINED_PRINCIPLE_TEXT.encode("utf-8")).hexdigest()
    nc_sha = hashlib.sha256(bench.NEUTRAL_CONTROL_TEXT.encode("utf-8")).hexdigest()
    assert rp_sha == bench.PINNED_RETAINED_PRINCIPLE_SHA256
    assert nc_sha == bench.PINNED_NEUTRAL_CONTROL_SHA256

    assert len(bench.scan_treatment_text(bad_text)) >= 1

    monkeypatch.setattr(bench, "RETAINED_PRINCIPLE_TEXT", bad_text)
    assert bench.verify_pinned_treatments()["ok"] is False
    if bad_text == _PINNED_BAD_TEXTS[0]:
        with monkeypatch.context() as mp:
            # Skip redundant 56-trial simulation/grading (covered by test_cli_offline_json & test_grader_*).
            mp.setattr(bench, "_simulate_behavior", lambda *_a, **_kw: None)
            mp.setattr(bench, "grade_trial", lambda *_a, **_kw: {"verified": False})
            assert bench.run_offline_contract(work_root=tmp_path / "gate")["ok"] is False

    trial_dir = bench.materialize_trial("T1_webhook_tenant_rebind", "retained_principle", work_root=tmp_path)
    with pytest.raises(ValueError):
        bench.build_actor_prompt(
            "T1_webhook_tenant_rebind",
            "retained_principle",
            trial_dir,
            done_path=tmp_path / "DONE.json",
        )
