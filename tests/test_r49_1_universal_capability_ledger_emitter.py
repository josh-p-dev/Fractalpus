"""Behavioral tests for fractalpus.octopus_ledger and emitter."""

from __future__ import annotations

import asyncio
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import fractalpus.octopus_ledger as ol
from fractalpus.octopus_ledger import emitter
from fractalpus.octopus_ledger.emitter import (
    LEDGER_FILENAME,
    SCHEMA_VERSION,
    VALID_EVENT_TYPES,
    emit_organ_event,
    instrument_organ,
    read_ledger_events,
    record_organ_activation,
    resolve_ledger_path,
    summarize_ledger,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(REPO_ROOT) if not existing else f"{REPO_ROOT}{os.pathsep}{existing}"
    return env


def test_constants_and_resolve_ledger_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert LEDGER_FILENAME == "capability_ledger.jsonl"
    assert SCHEMA_VERSION == "1.0"
    assert VALID_EVENT_TYPES == ("available", "enabled", "invoked", "effective")

    ops = tmp_path / "custom_ops"
    assert resolve_ledger_path(ops_dir=ops) == ops / LEDGER_FILENAME

    repo = tmp_path / "repo"
    assert resolve_ledger_path(repo_root=repo) == repo / ".ops" / LEDGER_FILENAME

    env_ops = tmp_path / "env_ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(env_ops))
    assert resolve_ledger_path() == env_ops / LEDGER_FILENAME

    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    assert resolve_ledger_path() == tmp_path / ".ops" / LEDGER_FILENAME


def test_concurrent_multiprocess_jsonl_writes(tmp_path: Path) -> None:
    ops_dir = tmp_path / "ops"
    num_workers = 6
    events_per_worker = 60
    start_at = time.time() + 0.6

    worker_script = (
        "import sys, time\n"
        "from fractalpus.octopus_ledger.emitter import emit_organ_event\n"
        "ops_dir, wid, count, start_at = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), float(sys.argv[4])\n"
        "delay = start_at - time.time()\n"
        "if delay > 0:\n"
        "    time.sleep(delay)\n"
        "for i in range(count):\n"
        "    rec = emit_organ_event(\n"
        "        f'organ.worker_{wid}',\n"
        "        'invoked' if i % 2 == 0 else 'effective',\n"
        "        phase='stress',\n"
        "        latency_ms=float(i),\n"
        "        tokens_saved_est=10,\n"
        "        cost_usd_saved=0.001,\n"
        "        detail={'worker': wid, 'seq': i, 'payload': 'x' * 80},\n"
        "        ops_dir=ops_dir,\n"
        "    )\n"
        "    assert rec is not None\n"
    )

    procs = [
        subprocess.Popen(
            [sys.executable, "-c", worker_script, str(ops_dir), str(wid), str(events_per_worker), str(start_at)],
            cwd=str(REPO_ROOT),
            env=_subprocess_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for wid in range(num_workers)
    ]

    for proc in procs:
        stdout, stderr = proc.communicate(timeout=30)
        assert proc.returncode == 0, f"worker failed ({proc.returncode}): stdout={stdout!r} stderr={stderr!r}"

    ledger_file = ops_dir / LEDGER_FILENAME
    assert ledger_file.exists()

    raw_lines = ledger_file.read_text(encoding="utf-8").splitlines()
    expected_total = num_workers * events_per_worker
    assert len(raw_lines) == expected_total

    seen_pairs: set[tuple[int, int]] = set()
    for line in raw_lines:
        parsed = json.loads(line)
        assert parsed["schema_version"] == SCHEMA_VERSION
        assert parsed["event_type"] == parsed["state"]
        assert parsed["ts_utc"] == parsed["timestamp_utc"]
        assert parsed["organ_id"] == parsed["capability_id"]
        seen_pairs.add((parsed["detail"]["worker"], parsed["detail"]["seq"]))

    assert len(seen_pairs) == expected_total


def test_emit_overhead_p95_under_1ms(tmp_path: Path) -> None:
    ops_dir = tmp_path / "ops_bench"

    # Warm up filesystem & module caches.
    for i in range(20):
        rec = emit_organ_event(
            "bench.organ",
            "invoked",
            phase="bench",
            detail={"warmup": i},
            ops_dir=ops_dir,
        )
        assert rec is not None

    samples_ms: list[float] = []
    iterations = 150
    for i in range(iterations):
        t0 = time.perf_counter()
        rec = emit_organ_event(
            "bench.organ",
            "effective",
            phase="bench",
            latency_ms=0.1,
            tokens_saved_est=5,
            cost_usd_saved=0.0005,
            detail={"i": i},
            ops_dir=ops_dir,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert rec is not None
        samples_ms.append(elapsed_ms)

    samples_ms.sort()
    median_ms = samples_ms[len(samples_ms) // 2]
    p95_ms = samples_ms[math.ceil(len(samples_ms) * 0.95) - 1]
    stats = f"p95={p95_ms:.3f}ms median={median_ms:.3f}ms max={samples_ms[-1]:.3f}ms"
    print(stats)
    written = read_ledger_events(ops_dir)
    assert [e["detail"]["i"] for e in written if e["event_type"] == "effective"] == list(range(iterations))
    assert p95_ms < 1.0, stats


@pytest.mark.skipif(os.name != "nt", reason="native Win32 handles")
def test_win32_rotation_and_handle_lifetime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    opened, closed = [], []
    native_open = emitter.win32_ops.open_append
    native_close = emitter.win32_ops.close_handle

    def track_open(path):
        handle = native_open(path)
        opened.append(handle)
        return handle

    def track_close(handle):
        result = native_close(handle)
        if result:
            closed.append(handle)
        return result

    monkeypatch.setattr(emitter.win32_ops, "open_append", track_open)
    monkeypatch.setattr(emitter.win32_ops, "close_handle", track_close)
    active = tmp_path / LEDGER_FILENAME
    rotated = tmp_path / "old.jsonl"
    assert emit_organ_event("before", "invoked", ops_dir=tmp_path)
    active.rename(rotated)
    assert emit_organ_event("after", "invoked", ops_dir=tmp_path)
    assert [e["organ_id"] for e in read_ledger_events(ledger_path=rotated)] == ["before"]
    assert [e["organ_id"] for e in read_ledger_events(tmp_path)] == ["after"]
    distinct_paths = 16
    for i in range(distinct_paths):
        assert emit_organ_event("distinct", "invoked", ops_dir=tmp_path / str(i))
        assert opened == closed
    assert len(opened) == distinct_paths + 2


@pytest.mark.skipif(os.name != "nt", reason="native Win32 WriteFile")
@pytest.mark.parametrize("raise_error", [False, True])
def test_win32_failed_append_closes_without_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raise_error: bool
) -> None:
    native_write, native_close = emitter.win32_ops.write_file, emitter.win32_ops.close_handle
    attempted, closed = [], []

    def fail_write(handle, payload, size, written, overlapped):
        attempted.append(handle)
        if raise_error:
            raise OSError("write failed")
        # A retry would append the full record after the truncated prefix.
        count = 2 if len(attempted) == 1 else size
        return native_write(handle, payload, count, written, overlapped)

    def track_close(handle):
        result = native_close(handle)
        if result:
            closed.append(handle)
        return result

    monkeypatch.setattr(emitter.win32_ops, "write_file", fail_write)
    monkeypatch.setattr(emitter.win32_ops, "close_handle", track_close)
    assert record_organ_activation("short", effective=True, ops_dir=tmp_path) is None
    assert len(attempted) == 1
    assert closed == attempted
    assert (tmp_path / LEDGER_FILENAME).read_bytes() == (b"" if raise_error else b'{"')


def test_posix_short_write_fails_without_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_write = os.write
    monkeypatch.setattr(emitter, "Path", type(tmp_path))
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(os, "write", lambda fd, data: native_write(fd, data[:2]))
    assert emit_organ_event("short", "invoked", ops_dir=tmp_path) is None
    assert (tmp_path / LEDGER_FILENAME).read_bytes() == b'{"'


def test_missing_cwd_fails_open(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing():
        raise OSError("working directory removed")

    with monkeypatch.context() as patch:
        patch.delenv("FRACTALPUS_OPS_DIR", raising=False)
        patch.setattr(Path, "cwd", staticmethod(missing))
        assert emit_organ_event("gone", "invoked") is None
        assert record_organ_activation("gone") is None
        assert record_organ_activation("gone", effective=True) is None


def test_lifecycle_rollup_smartscript_compat_and_filters(tmp_path: Path) -> None:
    ops_dir = tmp_path / "ops_rollup"
    ops_dir.mkdir(parents=True)

    # Full lifecycle for primary organ.
    for event_type in VALID_EVENT_TYPES:
        rec = emit_organ_event(
            "organ.alpha",
            event_type,
            phase="lifecycle",
            latency_ms=1.5 if event_type in ("invoked", "effective") else 0.0,
            tokens_saved_est=100 if event_type == "effective" else 0,
            cost_usd_saved=0.02 if event_type == "effective" else 0.0,
            ops_dir=ops_dir,
            kind="organ",
        )
        assert rec is not None

    # Another kind for filtering.
    emit_organ_event(
        "skill.beta",
        "effective",
        phase="runtime",
        latency_ms=3.0,
        tokens_saved_est=50,
        cost_usd_saved=0.01,
        ops_dir=ops_dir,
        kind="skill",
    )

    # Legacy SmartScript-style record + corrupted/blank lines.
    ledger_path = ops_dir / LEDGER_FILENAME
    smartscript_rec = {
        "capability_id": "smartscript.gamma",
        "kind": "smartscript",
        "state": "effective",
        "timestamp_utc": "2026-12-01T00:00:00Z",
        "detail": {"tokens_saved_est": 250},
    }
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write("\n")
        fh.write("{corrupted json line\n")
        fh.write(json.dumps(smartscript_rec) + "\n")

    events = read_ledger_events(ops_dir=ops_dir)
    expected_count = len(VALID_EVENT_TYPES) + 2
    assert len(events) == expected_count
    gamma = [e for e in events if e["capability_id"] == "smartscript.gamma"][0]
    assert gamma["event_type"] == "effective"
    assert gamma["ts_utc"] == "2026-12-01T00:00:00Z"
    assert gamma["organ_id"] == "smartscript.gamma"

    # Full rollup.
    summary = summarize_ledger(ops_dir=ops_dir)
    assert summary["schema_version"] == SCHEMA_VERSION
    assert summary["total_events"] == 6
    assert summary["totals"]["available"] == 1
    assert summary["totals"]["enabled"] == 1
    assert summary["totals"]["invoked"] == 1
    assert summary["totals"]["effective"] == 3
    assert summary["totals"]["tokens_saved_est"] == 400
    assert summary["totals"]["cost_usd_saved"] == pytest.approx(0.03)
    assert summary["totals"]["latency_ms"] == pytest.approx(6.0)
    assert {"organ.alpha", "skill.beta", "smartscript.gamma"}.issubset(summary["by_organ"])
    assert len(summary["by_organ"]) == 3
    assert summary["by_organ"]["smartscript.gamma"]["tokens_saved_est"] == 250
    assert summary["by_organ"]["smartscript.gamma"]["last_ts_utc"] == "2026-12-01T00:00:00Z"

    # Filter by organ_id.
    alpha_summary = summarize_ledger(ops_dir=ops_dir, organ_id="organ.alpha")
    assert alpha_summary["total_events"] == 4
    assert alpha_summary["totals"]["tokens_saved_est"] == 100
    assert "organ.alpha" in alpha_summary["by_organ"]
    assert "skill.beta" not in alpha_summary["by_organ"]
    assert "smartscript.gamma" not in alpha_summary["by_organ"]

    # Filter by kind.
    skill_summary = summarize_ledger(ops_dir=ops_dir, kind="skill")
    assert skill_summary["total_events"] == 1
    assert skill_summary["totals"]["tokens_saved_est"] == 50
    assert "skill.beta" in skill_summary["by_organ"]
    assert "organ.alpha" not in skill_summary["by_organ"]
    assert "smartscript.gamma" not in skill_summary["by_organ"]

    # Missing ledger file fails open.
    assert read_ledger_events(ops_dir=tmp_path / "does_not_exist") == []


def test_record_organ_activation_modes(tmp_path: Path) -> None:
    ops_dir = tmp_path / "ops_modes"

    with pytest.raises(ValueError):
        emit_organ_event("organ.x", "not_a_real_state", ops_dir=ops_dir)

    with pytest.raises(ValueError):
        record_organ_activation("organ.x", event_type="bogus", ops_dir=ops_dir)

    # 1. Explicit event_type.
    rec_explicit = record_organ_activation("organ.explicit", event_type="enabled", ops_dir=ops_dir)
    assert rec_explicit is not None
    assert rec_explicit["event_type"] == "enabled"

    # 2. invoked=True, effective=True -> emits 2 records sharing execution_id, returns effective.
    rec_both = record_organ_activation(
        "organ.both",
        invoked=True,
        effective=True,
        tokens_saved_est=42,
        ops_dir=ops_dir,
    )
    assert rec_both is not None
    assert rec_both["event_type"] == "effective"
    both_events = [e for e in read_ledger_events(ops_dir=ops_dir) if e["organ_id"] == "organ.both"]
    assert len(both_events) == 2
    assert [e["event_type"] for e in both_events] == ["invoked", "effective"]
    assert both_events[0]["execution_id"] == both_events[1]["execution_id"] == rec_both["execution_id"]

    # 3. effective=True, invoked=False -> emits effective only.
    rec_eff_only = record_organ_activation("organ.eff_only", invoked=False, effective=True, ops_dir=ops_dir)
    assert rec_eff_only is not None
    assert rec_eff_only["event_type"] == "effective"
    assert len([e for e in read_ledger_events(ops_dir=ops_dir) if e["organ_id"] == "organ.eff_only"]) == 1

    # 4. invoked=True, effective=False -> emits invoked only.
    rec_inv_only = record_organ_activation("organ.inv_only", invoked=True, effective=False, ops_dir=ops_dir)
    assert rec_inv_only is not None
    assert rec_inv_only["event_type"] == "invoked"
    assert len([e for e in read_ledger_events(ops_dir=ops_dir) if e["organ_id"] == "organ.inv_only"]) == 1

    # 5. invoked=False, effective=False -> emits available only.
    rec_avail = record_organ_activation("organ.avail", invoked=False, effective=False, ops_dir=ops_dir)
    assert rec_avail is not None
    assert rec_avail["event_type"] == "available"
    assert len([e for e in read_ledger_events(ops_dir=ops_dir) if e["organ_id"] == "organ.avail"]) == 1


def test_instrument_organ_sync_async_context_and_errors(tmp_path: Path) -> None:
    ops_dir = tmp_path / "ops_inst"

    # Sync decorator (default effective=True on normal return).
    @instrument_organ("inst.sync_ok", phase="hook", ops_dir=ops_dir, tokens_saved_est=25)
    def sync_ok(x: int) -> int:
        return x * 2

    assert sync_ok(21) == 42

    # Async decorator with effective_predicate returning False.
    @instrument_organ(
        "inst.async_pred_false",
        phase="hook",
        ops_dir=ops_dir,
        effective_predicate=lambda res: res > 100,
    )
    async def async_small() -> int:
        await asyncio.sleep(0.001)
        return 7

    assert asyncio.run(async_small()) == 7

    # Failing effective_predicate must fail-open to effective=False without raising.
    def bad_pred(_: object) -> bool:
        raise RuntimeError("predicate boom")

    @instrument_organ("inst.pred_error", phase="hook", ops_dir=ops_dir, effective_predicate=bad_pred)
    def sync_with_bad_pred() -> str:
        return "ok"

    assert sync_with_bad_pred() == "ok"

    # Sync context manager with mark_effective.
    with instrument_organ("inst.ctx_sync", phase="runtime", ops_dir=ops_dir) as span:
        span.mark_effective(tokens_saved_est=120, cost_usd_saved=0.05)

    # Async context manager without mark_effective -> invoked only.
    async def run_async_ctx() -> None:
        async with instrument_organ("inst.ctx_async", phase="runtime", ops_dir=ops_dir):
            await asyncio.sleep(0.001)

    asyncio.run(run_async_ctx())

    # Exception propagation + failure receipt with error_type.
    @instrument_organ("inst.sync_boom", phase="hook", ops_dir=ops_dir)
    def sync_boom() -> None:
        raise ValueError("kaboom")

    with pytest.raises(ValueError, match="kaboom"):
        sync_boom()

    events = read_ledger_events(ops_dir=ops_dir)
    by_organ: dict[str, list[dict[str, object]]] = {}
    for ev in events:
        by_organ.setdefault(str(ev["organ_id"]), []).append(ev)

    assert [e["event_type"] for e in by_organ["inst.sync_ok"]] == ["invoked", "effective"]
    assert by_organ["inst.sync_ok"][-1]["tokens_saved_est"] == 25

    assert [e["event_type"] for e in by_organ["inst.async_pred_false"]] == ["invoked"]
    assert [e["event_type"] for e in by_organ["inst.pred_error"]] == ["invoked"]

    assert [e["event_type"] for e in by_organ["inst.ctx_sync"]] == ["invoked", "effective"]
    assert by_organ["inst.ctx_sync"][-1]["tokens_saved_est"] == 120
    assert by_organ["inst.ctx_sync"][-1]["cost_usd_saved"] == pytest.approx(0.05)

    assert [e["event_type"] for e in by_organ["inst.ctx_async"]] == ["invoked"]

    assert [e["event_type"] for e in by_organ["inst.sync_boom"]] == ["invoked"]
    assert by_organ["inst.sync_boom"][0]["detail"]["error_type"] == "ValueError"


def test_redact_serialized_secrets_before_return_and_append(tmp_path: Path) -> None:
    detail = {
        "apiKey": "private-a",
        "apikey": "private-b",
        "API_KEY": "private-c",
        "privateKey": "private-d",
        "nested": ["bearer private-e", b"ghp_private-f", "GhP_private-g", Path("GITHUB_PAT_private-h")],
        "count": 7,
    }
    rec = record_organ_activation(
        "task-runner", effective=True, detail=detail, phase="BEARER private-i", tokens_saved_est=39, ops_dir=tmp_path
    )
    assert rec is not None
    raw = (tmp_path / LEDGER_FILENAME).read_text(encoding="utf-8")
    assert "private-" not in raw
    assert "private-" not in str(rec)
    assert rec["organ_id"] == "task-runner"
    assert rec["detail"]["nested"] == ["[REDACTED]"] * 4
    assert rec["detail"]["count"] == 7
    assert detail["apiKey"] == "private-a"
    assert json.loads(raw.splitlines()[-1]) == rec
    assert summarize_ledger(tmp_path)["totals"]["tokens_saved_est"] == 39


def test_secret_scrubbing_and_fail_open_unwritable_path(tmp_path: Path) -> None:
    ops_dir = tmp_path / "ops_secrets"
    detail = {
        "api_key": "should-not-leak-1",
        "token": "should-not-leak-2",
        "password": "should-not-leak-3",
        "authorization": "Bearer abcdefghijklmnopqrstuvwxyz",
        "nested": {
            "client_secret": "super-secret",
            "safe_note": "hello world",
            "items": [
                "ghp_" + "1234567890abcdefghijklmnop",
                "github_pat_" + "1234567890abcdef",
                ("sk-" + "proj-1234567890abcdef", "AIza" + "SyD1234567890abcdef"),
            ],
        },
        "aws": "AKIA" + "IOSFODNN7EXAMPLE",
        "auth_header": "Bearer tok_123456789",
    }

    rec = emit_organ_event("organ.sec", "invoked", detail=detail, ops_dir=ops_dir)
    assert rec is not None

    raw_text = (ops_dir / LEDGER_FILENAME).read_text(encoding="utf-8")
    for leaked in (
        "should-not-leak-1",
        "should-not-leak-2",
        "should-not-leak-3",
        "super-secret",
        "ghp_" + "1234567890",
        "github_pat_" + "1234567890",
        "sk-" + "proj-1234567890",
        "AIza" + "SyD1234567890",
        "AKIA" + "IOSFODNN7EXAMPLE",
        "tok_123456789",
    ):
        assert leaked not in raw_text, f"secret leaked into ledger: {leaked}"

    scrubbed = rec["detail"]
    assert scrubbed["api_key"] == "[REDACTED]"
    assert scrubbed["token"] == "[REDACTED]"
    assert scrubbed["password"] == "[REDACTED]"
    assert scrubbed["authorization"] == "[REDACTED]"
    assert scrubbed["nested"]["client_secret"] == "[REDACTED]"
    assert scrubbed["nested"]["safe_note"] == "hello world"
    for item in scrubbed["nested"]["items"]:
        if isinstance(item, list):
            for sub in item:
                assert "[REDACTED]" in sub
        else:
            assert "[REDACTED]" in item
    assert "[REDACTED]" in scrubbed["aws"]
    assert "[REDACTED]" in scrubbed["auth_header"]

    # Fail-open when ops_dir points to an existing regular file (cannot create ledger inside it).
    blocker_file = tmp_path / "not_a_dir"
    blocker_file.write_text("blocker", encoding="utf-8")
    assert emit_organ_event("organ.failopen", "invoked", ops_dir=blocker_file) is None
    assert record_organ_activation("organ.failopen", invoked=True, effective=True, ops_dir=blocker_file) is None


def test_package_root_lazy_reexport_avoids_eager_census_import() -> None:
    check_script = (
        "import sys\n"
        "import fractalpus.octopus_ledger as ol\n"
        "assert 'fractalpus.octopus_ledger.census' not in sys.modules, 'census was eagerly imported'\n"
        "assert ol.LEDGER_FILENAME == 'capability_ledger.jsonl'\n"
        "assert callable(ol.emit_organ_event)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", check_script],
        cwd=str(REPO_ROOT),
        env=_subprocess_env(),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"lazy import check failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert ol.LEDGER_FILENAME == LEDGER_FILENAME
