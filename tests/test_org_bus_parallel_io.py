"""Unit and concurrency benchmark tests for fractalpus.bus_io and fractalpus.bus_parallel."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from fractalpus.bus_io import (
    TERMINAL_SHIFT_STATUSES,
    BusUserError,
    append_jsonl_locked,
    atomic_write_json,
    canonical_path_key,
    file_lock,
    has_active_background_task,
    is_not_found_error,
)
from fractalpus.bus_parallel import (
    RpcResult,
    parallel_fetch_status,
    parallel_map_rpc,
    parallel_retire_tree,
)


# ---------------------------------------------------------------------------
# fractalpus.bus_io tests
# ---------------------------------------------------------------------------


class TestTerminalShiftStatuses:
    def test_is_frozenset_with_required_statuses(self) -> None:
        assert isinstance(TERMINAL_SHIFT_STATUSES, frozenset)
        assert {"retired", "completed", "done", "archived"}.issubset(
            TERMINAL_SHIFT_STATUSES
        )


class TestBusUserError:
    def test_subclass_and_defaults(self) -> None:
        err = BusUserError("bad input")
        assert isinstance(err, ValueError)
        assert str(err) == "bad input"
        assert err.exit_code == 2
        assert err.hint == ""
        assert err.to_dict() == {"error": "bad input", "exit_code": 2, "hint": ""}

    def test_custom_exit_code_and_hint(self) -> None:
        err = BusUserError("missing cid", exit_code=4, hint="run bus list")
        assert err.exit_code == 4
        assert err.hint == "run bus list"
        assert err.to_dict() == {
            "error": "missing cid",
            "exit_code": 4,
            "hint": "run bus list",
        }


class TestCanonicalPathKey:
    def test_normalizes_separators_and_redundancies(self, tmp_path: Path) -> None:
        base = tmp_path / "alpha" / "beta.json"
        variant_slash = str(base).replace("\\", "/")
        variant_double = str(tmp_path) + "//alpha/./beta.json"
        variant_parent = str(tmp_path / "alpha" / "sub" / ".." / "beta.json")

        key_base = canonical_path_key(base)
        assert "\\" not in key_base
        assert canonical_path_key(variant_slash) == key_base
        assert canonical_path_key(variant_double) == key_base
        assert canonical_path_key(variant_parent) == key_base

    def test_windows_case_insensitivity(self, tmp_path: Path) -> None:
        if sys.platform != "win32":
            pytest.skip("Windows casing normalization only applies on win32")
        p = str(tmp_path / "MyDir" / "File.JSON")
        assert canonical_path_key(p.upper()) == canonical_path_key(p.lower())
        assert canonical_path_key(p.replace("\\", "/")) == canonical_path_key(p)


class TestIsNotFoundError:
    @pytest.mark.parametrize(
        "value",
        [
            "not found",
            "Resource NOT FOUND in store",
            "HTTP 404 error",
            "404",
            "No such conversation: abc-123",
            "UNKNOWN CONVERSATION id",
            "File does not exist",
            "code = NOT_FOUND",
            "status: not_found",
            "gRPC NOT_FOUND error",
            "conversation route not found",
            RuntimeError("Conversation Not Found"),
            KeyError("no such conversation"),
            Exception("404 unknown conversation"),
            FileNotFoundError("does not exist"),
        ],
    )
    def test_matches_positive_cases(self, value: BaseException | str) -> None:
        assert is_not_found_error(value) is True

    @pytest.mark.parametrize(
        "value",
        [
            "",
            "ok",
            "permission denied",
            PermissionError("access denied"),
            TimeoutError("timed out"),
            ValueError("invalid json"),
            "method not found",
            "endpoint not found",
            "route not found",
        ],
    )
    def test_rejects_negative_cases(self, value: BaseException | str) -> None:
        assert is_not_found_error(value) is False


class TestFileLock:
    def test_creates_lockfile_while_held_and_removes_after(self, tmp_path: Path) -> None:
        target = tmp_path / "nested" / "state.json"
        lock_path = Path(f"{target}.lock")

        with file_lock(target, timeout_s=2.0, stale_s=60.0):
            assert lock_path.exists()
            payload = json.loads(lock_path.read_text(encoding="utf-8"))
            assert payload["pid"] == os.getpid()
            assert isinstance(payload["ts"], (int, float))

        assert not lock_path.exists()

    def test_recovers_stale_mtime_lock(self, tmp_path: Path) -> None:
        target = tmp_path / "stale.json"
        lock_path = Path(f"{target}.lock")
        lock_path.write_text(
            json.dumps({"pid": os.getpid(), "ts": time.time() - 3600}),
            encoding="utf-8",
        )
        old_time = time.time() - 3600
        os.utime(lock_path, (old_time, old_time))

        with file_lock(target, timeout_s=1.0, stale_s=1.0):
            assert lock_path.exists()
        assert not lock_path.exists()

    def test_recovers_dead_pid_lock(self, tmp_path: Path) -> None:
        target = tmp_path / "deadpid.json"
        lock_path = Path(f"{target}.lock")
        # Non-existent high PID with fresh timestamp
        lock_path.write_text(
            json.dumps({"pid": 999999, "ts": time.time()}),
            encoding="utf-8",
        )

        with file_lock(target, timeout_s=1.0, stale_s=60.0):
            assert lock_path.exists()
            payload = json.loads(lock_path.read_text(encoding="utf-8"))
            assert payload["pid"] == os.getpid()
        assert not lock_path.exists()

    def test_timeout_when_held_by_live_current_pid(self, tmp_path: Path) -> None:
        target = tmp_path / "held.json"
        lock_path = Path(f"{target}.lock")
        lock_path.write_text(
            json.dumps({"pid": os.getpid(), "ts": time.time()}),
            encoding="utf-8",
        )

        with pytest.raises(TimeoutError):
            with file_lock(target, timeout_s=0.15, stale_s=60.0):
                pass


class TestAtomicWriteJson:
    def test_creates_parents_writes_and_overwrites(self, tmp_path: Path) -> None:
        target = tmp_path / "deep" / "dir" / "data.json"
        ret = atomic_write_json(target, {"a": 1, "b": [2, 3]})
        assert isinstance(ret, Path)
        assert ret == target
        assert json.loads(target.read_text(encoding="utf-8")) == {"a": 1, "b": [2, 3]}

        # Overwrite atomically
        ret2 = atomic_write_json(target, {"a": 99, "updated": True}, indent=2)
        assert ret2 == target
        assert json.loads(target.read_text(encoding="utf-8")) == {"a": 99, "updated": True}

    def test_retries_transient_permission_error_and_leaves_no_tmp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = tmp_path / "retry.json"
        real_replace = os.replace
        calls = {"n": 0}
        sleeps: list[float] = []

        def flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            calls["n"] += 1
            if calls["n"] <= 2:
                raise PermissionError("simulated AV lock")
            real_replace(src, dst)

        monkeypatch.setattr(os, "replace", flaky_replace)
        monkeypatch.setattr(time, "sleep", sleeps.append)

        ret = atomic_write_json(target, {"ok": True, "attempt": 3})
        assert ret == target
        assert calls["n"] == 3
        assert sleeps == [pytest.approx(0.01), pytest.approx(0.02)]
        assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True, "attempt": 3}
        assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []

    def test_exhausted_permission_error_reraises_and_cleans_up_tmp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = tmp_path / "exhausted.json"
        calls = {"n": 0}
        sleeps: list[float] = []

        def always_locked(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            calls["n"] += 1
            raise PermissionError("persistent lock")

        monkeypatch.setattr(os, "replace", always_locked)
        monkeypatch.setattr(time, "sleep", sleeps.append)

        with pytest.raises(PermissionError, match="persistent lock"):
            atomic_write_json(target, {"ok": False})

        assert calls["n"] == 6
        assert len(sleeps) == 5
        assert not target.exists()
        assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []


class TestAppendJsonlLocked:
    def test_creates_parents_and_appends_compact_lines(self, tmp_path: Path) -> None:
        log = tmp_path / "logs" / "events.jsonl"
        r1 = append_jsonl_locked(log, {"seq": 1, "msg": "one"})
        r2 = append_jsonl_locked(log, {"seq": 2, "msg": "two"})
        assert isinstance(r1, Path) and r1 == log
        assert isinstance(r2, Path) and r2 == log

        lines = log.read_text(encoding="utf-8").splitlines()
        assert lines == [
            '{"seq":1,"msg":"one"}',
            '{"seq":2,"msg":"two"}',
        ]

    def test_concurrent_thread_appends_have_zero_corruption(self, tmp_path: Path) -> None:
        log = tmp_path / "concurrent.jsonl"
        n_threads = 4
        per_thread = 10
        barrier = threading.Barrier(n_threads)
        errors: list[BaseException] = []

        def _worker(tid: int) -> None:
            try:
                barrier.wait(timeout=5.0)
                for i in range(per_thread):
                    append_jsonl_locked(log, {"tid": tid, "i": i, "payload": "x" * 20})
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(t,)) for t in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15.0)

        assert not errors, f"concurrent append errors: {errors}"
        lines = log.read_text(encoding="utf-8").splitlines()
        assert len(lines) == n_threads * per_thread
        parsed = [json.loads(line) for line in lines]
        assert {(r["tid"], r["i"]) for r in parsed} == {
            (t, i) for t in range(n_threads) for i in range(per_thread)
        }


class TestHasActiveBackgroundTask:
    def test_missing_dir_fails_open(self, tmp_path: Path) -> None:
        active, info = has_active_background_task("missing-cid", brain_root=tmp_path)
        assert active is False
        assert info == {}

    def test_recent_active_file(self, tmp_path: Path) -> None:
        cid = "cid-active"
        tasks_dir = tmp_path / cid / ".system_generated" / "tasks"
        tasks_dir.mkdir(parents=True)
        task_file = tasks_dir / "task-1.log"
        task_file.write_text("running", encoding="utf-8")
        now_s = 1_700_000_100.0
        os.utime(task_file, (now_s - 10.0, now_s - 10.0))

        active, info = has_active_background_task(
            cid, brain_root=tmp_path, active_window_s=120.0, now_s=now_s
        )
        assert active is True
        assert "task-1.log" in info["active_task_files"][0]
        assert info["latest_mtime_age_s"] == pytest.approx(10.0, abs=1.0)

    def test_stale_file_is_inactive(self, tmp_path: Path) -> None:
        cid = "cid-stale"
        tasks_dir = tmp_path / cid / ".system_generated" / "tasks"
        tasks_dir.mkdir(parents=True)
        task_file = tasks_dir / "old-task.json"
        task_file.write_text("{}", encoding="utf-8")
        now_s = 1_700_000_500.0
        os.utime(task_file, (now_s - 300.0, now_s - 300.0))

        active, info = has_active_background_task(
            cid, brain_root=tmp_path, active_window_s=120.0, now_s=now_s
        )
        assert active is False
        assert info["active_task_files"] == []
        assert info["latest_mtime_age_s"] == pytest.approx(300.0, abs=1.0)


# ---------------------------------------------------------------------------
# fractalpus.bus_parallel tests
# ---------------------------------------------------------------------------


class TestParallelMapRpc:
    def test_retry_on_timeout_error_recovers(self) -> None:
        attempts: dict[str, int] = {}

        def _fn(item: str) -> str:
            attempts[item] = attempts.get(item, 0) + 1
            if attempts[item] == 1:
                raise TimeoutError("transient timeout")
            return f"ok:{item}"

        results = parallel_map_rpc(
            ["a", "b"],
            _fn,
            max_workers=2,
            timeout_s=2.0,
            retries=1,
            retry_backoff_s=0.01,
        )
        assert all(isinstance(r, RpcResult) and r.ok for r in results)
        assert [r.value for r in results] == ["ok:a", "ok:b"]
        assert attempts == {"a": 2, "b": 2}

    def test_retry_on_timed_out_flag_recovers(self) -> None:
        attempts: dict[int, int] = {}
        lock = threading.Lock()

        def _fn(item: int) -> int:
            with lock:
                attempts[item] = attempts.get(item, 0) + 1
                count = attempts[item]
            if count == 1:
                time.sleep(0.35)
            return item * 10

        results = parallel_map_rpc(
            [1, 2],
            _fn,
            max_workers=2,
            timeout_s=0.08,
            retries=1,
            retry_backoff_s=0.01,
        )
        assert all(r.ok for r in results)
        assert [r.value for r in results] == [10, 20]
        assert attempts == {1: 2, 2: 2}

    def test_does_not_retry_non_timeout_errors(self) -> None:
        calls = 0

        def _fn(item: str) -> str:
            nonlocal calls
            calls += 1
            raise ValueError(f"bad:{item}")

        results = parallel_map_rpc(
            ["only"],
            _fn,
            max_workers=1,
            timeout_s=2.0,
            retries=3,
            retry_backoff_s=0.01,
        )
        assert len(results) == 1
        assert not results[0].ok
        assert not results[0].timed_out
        assert "ValueError: bad:only" in (results[0].error or "")
        assert calls == 1

    def test_preserves_deterministic_ordering_across_retries(self) -> None:
        attempts: dict[int, int] = {}
        lock = threading.Lock()

        def _fn(idx: int) -> str:
            with lock:
                attempts[idx] = attempts.get(idx, 0) + 1
                n = attempts[idx]
            if idx % 2 == 0 and n == 1:
                raise TimeoutError("retry even")
            time.sleep((4 - idx) * 0.005)
            return f"v-{idx}"

        results = parallel_map_rpc(
            [0, 1, 2, 3, 4],
            _fn,
            max_workers=5,
            timeout_s=2.0,
            retries=1,
            retry_backoff_s=0.01,
        )
        assert [r.index for r in results] == [0, 1, 2, 3, 4]
        assert [r.item for r in results] == [0, 1, 2, 3, 4]
        assert [r.value for r in results] == ["v-0", "v-1", "v-2", "v-3", "v-4"]
        assert all(r.ok for r in results)


class TestParallelRetireTree:
    def test_default_retries_recovers_from_single_timeout(self) -> None:
        attempts: dict[str, int] = {}

        def _retire(cid: str) -> str:
            attempts[cid] = attempts.get(cid, 0) + 1
            if attempts[cid] == 1:
                raise TimeoutError("rpc timeout")
            return f"retired:{cid}"

        results = parallel_retire_tree(
            ["cid-1", "cid-2"],
            _retire,
            max_workers=2,
            timeout_s=2.0,
            retry_backoff_s=0.01,
        )
        assert all(r.ok for r in results)
        assert [r.value for r in results] == ["retired:cid-1", "retired:cid-2"]
        assert attempts == {"cid-1": 2, "cid-2": 2}


class TestParallelFetchStatusBenchmark:
    def test_96_rpcs_speedup_over_10x(self) -> None:
        n_calls = 96
        sleep_s = 0.05
        sequential_s = n_calls * sleep_s  # 4.8s

        def _fetch(idx: int) -> dict[str, int]:
            time.sleep(sleep_s)
            return {"idx": idx}

        t0 = time.perf_counter()
        results = parallel_fetch_status(
            range(n_calls), _fetch, max_workers=16, timeout_s=5.0
        )
        elapsed_s = time.perf_counter() - t0
        speedup = sequential_s / elapsed_s if elapsed_s > 0 else float("inf")

        assert len(results) == n_calls
        assert all(r.ok for r in results)
        assert [r.value["idx"] for r in results if r.value is not None] == list(range(n_calls))
        if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
            assert elapsed_s < 2.0, f"elapsed_s={elapsed_s:.3f}s >= 2.0s"
            assert speedup >= 10.0, f"speedup={speedup:.2f}x < 10.0x"
