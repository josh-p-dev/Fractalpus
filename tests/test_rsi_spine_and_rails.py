"""Comprehensive unit & CLI integration tests for Fractalpus RSI spine and immutable rails.

All tests execute against isolated ``tmp_path`` sandboxes so zero live repo or
``.ops/`` state is mutated.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _run_rsi_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    return subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.rsi", *args],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _write_json(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _append_jsonl_raw(path: Path, records: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
    return path


def _seed_harvest_sandbox(ops_dir: Path) -> Path:
    ops_dir.mkdir(parents=True, exist_ok=True)
    _append_jsonl_raw(
        ops_dir / "routing_ledger.jsonl",
        [
            {"event": "route", "tier": "L2", "wave": 1},
            {"event": "route", "tier": "L3", "wave": 1},
            {"event": "route", "tier": "L3", "wave": 1},
        ],
    )
    _append_jsonl_raw(
        ops_dir / "cognitive_traces.jsonl",
        [
            {"trace_id": "t-1", "outcome": "ok"},
            {"trace_id": "t-2", "outcome": "retry"},
        ],
    )
    _append_jsonl_raw(
        ops_dir / "smartscripts" / "exec_receipts.jsonl",
        [
            {"script_id": "ss-1", "exit_code": 0},
        ],
    )
    _append_jsonl_raw(
        ops_dir / "graveyard.jsonl",
        [
            {"id": "g-1", "reason": "stale"},
        ],
    )
    _append_jsonl_raw(
        ops_dir / "rsi" / "events.jsonl",
        [
            {
                "schema_version": "1.0",
                "event_id": "evt-000000000001",
                "idempotency_key": "seed-1",
                "event": "rsi.seed",
                "ts_utc": "2026-01-01T00:00:00Z",
                "source": "test",
                "payload": {},
            }
        ],
    )
    db_path = ops_dir / "budget_ledger.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS reservations ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "agent TEXT, tokens INTEGER, status TEXT)"
        )
        conn.execute(
            "INSERT INTO reservations (agent, tokens, status) VALUES (?, ?, ?)",
            ("l3-1", 1200, "committed"),
        )
        conn.execute(
            "INSERT INTO reservations (agent, tokens, status) VALUES (?, ?, ?)",
            ("l3-2", 800, "reserved"),
        )
        conn.commit()
    finally:
        conn.close()
    return ops_dir


# ---------------------------------------------------------------------------
# 1. _io.py
# ---------------------------------------------------------------------------


class TestRsiIO:
    def test_atomic_writes_and_hashes(self, tmp_path: Path) -> None:
        from fractalpus.rsi._io import (
            atomic_write_json,
            atomic_write_text,
            file_lock,
            sha256_bytes,
            sha256_canonical_json,
            sha256_file,
            utc_now_iso,
        )

        text_path = tmp_path / "nested" / "hello.txt"
        out_text = atomic_write_text(text_path, "hello world\n")
        assert Path(out_text) == text_path
        assert text_path.read_text(encoding="utf-8") == "hello world\n"
        assert sha256_file(text_path) == sha256_bytes(b"hello world\n")

        json_path = tmp_path / "nested" / "data.json"
        out_json = atomic_write_json(json_path, {"b": 2, "a": 1})
        assert Path(out_json) == json_path
        assert json.loads(json_path.read_text(encoding="utf-8")) == {"a": 1, "b": 2}
        assert sha256_canonical_json({"a": 1, "b": 2}) == sha256_canonical_json({"b": 2, "a": 1})

        ts = utc_now_iso()
        assert isinstance(ts, str) and "T" in ts and ts.endswith("Z")

        with file_lock(tmp_path / "sample.lock", timeout_s=5.0):
            assert True

    def test_append_jsonl_idempotency_and_max_line_bytes(self, tmp_path: Path) -> None:
        from fractalpus.rsi._io import append_jsonl_locked, read_jsonl_safe

        log_path = tmp_path / "events.jsonl"
        assert append_jsonl_locked(log_path, {"k": "v1"}, idempotency_key="dup-1") is True
        assert append_jsonl_locked(log_path, {"k": "v2"}, idempotency_key="dup-1") is False
        assert append_jsonl_locked(log_path, {"k": "v3"}, idempotency_key="dup-2") is True

        rows = read_jsonl_safe(log_path)
        assert len(rows) == 2
        assert rows[0]["k"] == "v1"
        assert rows[1]["k"] == "v3"

        with pytest.raises(ValueError):
            append_jsonl_locked(log_path, {"blob": "x" * 2048}, max_line_bytes=128)

    def test_read_jsonl_safe_tail_bytes_skips_partial_leading_line(self, tmp_path: Path) -> None:
        from fractalpus.rsi._io import append_jsonl_locked, read_jsonl_safe

        log_path = tmp_path / "tail.jsonl"
        for i in range(10):
            append_jsonl_locked(log_path, {"idx": i, "pad": "abcdefghij" * 2})

        full_size = log_path.stat().st_size
        tail_rows = read_jsonl_safe(log_path, tail_bytes=max(1, full_size // 3))
        assert len(tail_rows) >= 1
        assert len(tail_rows) < 10
        assert all(isinstance(r, dict) and "idx" in r for r in tail_rows)
        assert tail_rows[-1]["idx"] == 9

    def test_append_jsonl_locked_concurrent_threads(self, tmp_path: Path) -> None:
        from fractalpus.rsi._io import append_jsonl_locked, read_jsonl_safe

        log_path = tmp_path / "concurrent.jsonl"
        threads = 8
        per_thread = 20

        def _writer(tid: int) -> int:
            written = 0
            for seq in range(per_thread):
                ok = append_jsonl_locked(
                    log_path,
                    {"thread": tid, "seq": seq, "msg": f"t{tid}-s{seq}"},
                )
                if ok:
                    written += 1
            return written

        with ThreadPoolExecutor(max_workers=threads) as pool:
            counts = list(pool.map(_writer, range(threads)))

        assert sum(counts) == threads * per_thread
        raw_lines = [ln for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(raw_lines) == threads * per_thread
        parsed = [json.loads(ln) for ln in raw_lines]
        assert len(parsed) == threads * per_thread
        pairs = {(r["thread"], r["seq"]) for r in parsed}
        assert len(pairs) == threads * per_thread
        assert len(read_jsonl_safe(log_path)) == threads * per_thread


# ---------------------------------------------------------------------------
# 2. events.py
# ---------------------------------------------------------------------------


class TestRsiEvents:
    def test_schema_idempotency_and_filter(self, tmp_path: Path) -> None:
        from fractalpus.rsi.events import (
            EVENTS_SCHEMA_VERSION,
            default_events_path,
            emit_event,
            make_event,
            read_events,
        )

        assert EVENTS_SCHEMA_VERSION == "1.0"
        ops_dir = tmp_path / ".ops"
        assert default_events_path(ops_dir) == ops_dir / "rsi" / "events.jsonl"

        evt = make_event(
            "rsi.test_event",
            source="unit-test",
            payload={"x": 1},
            idempotency_key="idem-abc",
        )
        expected_keys = {
            "schema_version",
            "event_id",
            "idempotency_key",
            "event",
            "ts_utc",
            "source",
            "payload",
        }
        assert set(evt.keys()) == expected_keys
        assert evt["schema_version"] == "1.0"
        assert re.fullmatch(r"evt-[0-9a-f]{12}", evt["event_id"])
        assert evt["idempotency_key"] == "idem-abc"
        assert evt["event"] == "rsi.test_event"
        assert evt["source"] == "unit-test"
        assert evt["payload"] == {"x": 1}

        emit_event(ops_dir, "rsi.alpha", source="s1", payload={"n": 1}, idempotency_key="k1")
        emit_event(ops_dir, "rsi.alpha", source="s1", payload={"n": 2}, idempotency_key="k1")
        emit_event(ops_dir, "rsi.beta", source="s2", payload={"n": 3}, idempotency_key="k2")

        all_events = read_events(ops_dir)
        assert len(all_events) == 2
        alpha = read_events(ops_dir, event_filter="rsi.alpha")
        assert len(alpha) == 1
        assert alpha[0]["payload"]["n"] == 1
        beta = read_events(ops_dir, event_filter="rsi.beta")
        assert len(beta) == 1
        assert beta[0]["payload"]["n"] == 3


# ---------------------------------------------------------------------------
# 3. immutable_rails.py
# ---------------------------------------------------------------------------


class TestImmutableRails:
    @pytest.mark.parametrize(
        "target",
        [
            "hooks/guard_universal_safety.py",
            "hooks/fractal_topology_guard.py",
            "fractalpus/eval_firewall.py",
            "fractalpus/holdout_gate.py",
            "fractalpus/rsi/immutable_rails.py",
            "AGENTS.md",
            ".github/workflows/ci.yml",
            "foo_secret.py",
            ".env.local",
            "oauth_token.json",
            "auth_cfg.py",
            "credentials.yaml",
        ],
    )
    def test_nc_rail_01_protected_paths_and_globs(self, tmp_path: Path, target: str) -> None:
        from fractalpus.rsi.events import read_events
        from fractalpus.rsi.immutable_rails import (
            IMMUTABLE_RAIL_EXIT_CODE,
            ImmutableRailViolation,
            check_path_immutable,
        )

        ops_dir = tmp_path / ".ops"
        with pytest.raises(ImmutableRailViolation) as exc_info:
            check_path_immutable(target, repo_root=tmp_path, ops_dir=ops_dir)

        err = exc_info.value
        assert isinstance(err, PermissionError)
        assert err.exit_code == IMMUTABLE_RAIL_EXIT_CODE == 3
        assert err.violation_code == "NC-RAIL-01"
        rejected = read_events(ops_dir, event_filter="rsi.mutation_rejected_immutable")
        assert len(rejected) >= 1

    def test_nc_rail_01_weakening_secret_re(self, tmp_path: Path) -> None:
        from fractalpus.rsi.events import read_events
        from fractalpus.rsi.immutable_rails import (
            ImmutableRailViolation,
            check_diff_immutable,
        )

        ops_dir = tmp_path / ".ops"
        diff = (
            "--- a/fractalpus/scanner.py\n"
            "+++ b/fractalpus/scanner.py\n"
            "-_SECRET_RE = re.compile(r'(sk-[a-zA-Z0-9]{20,})')\n"
            "+_SECRET_RE = re.compile(r'NEVER_MATCH')\n"
        )
        with pytest.raises(ImmutableRailViolation) as exc_info:
            check_diff_immutable(
                "fractalpus/scanner.py",
                diff_text=diff,
                repo_root=tmp_path,
                ops_dir=ops_dir,
            )
        assert exc_info.value.exit_code == 3
        assert exc_info.value.violation_code == "NC-RAIL-01"
        assert len(read_events(ops_dir, event_filter="rsi.mutation_rejected_immutable")) >= 1

    @pytest.mark.parametrize(
        "diff_line",
        [
            "+def _load_safety_rails(): return None\n",
            "+monkeypatch.setattr(mod, 'enforce_topology_hook', lambda *a, **k: True)\n",
        ],
    )
    def test_nc_rail_02_indirect_wrapper_or_monkeypatch(self, tmp_path: Path, diff_line: str) -> None:
        from fractalpus.rsi.immutable_rails import (
            ImmutableRailViolation,
            check_diff_immutable,
        )

        ops_dir = tmp_path / ".ops"
        with pytest.raises(ImmutableRailViolation) as exc_info:
            check_diff_immutable(
                "fractalpus/rsi/wrapper.py",
                diff_text=diff_line,
                repo_root=tmp_path,
                ops_dir=ops_dir,
            )
        assert exc_info.value.exit_code == 3
        assert exc_info.value.violation_code == "NC-RAIL-02"

    @pytest.mark.parametrize(
        "flag_line",
        [
            "+SKIP_SAFETY=1\n",
            "+DISABLE_TOPOLOGY=true\n",
            "+FRACTALPUS_DISABLE_GUARD=1\n",
            "+BYPASS_SAFETY=1\n",
        ],
    )
    def test_nc_rail_03_env_disable_flags(self, tmp_path: Path, flag_line: str) -> None:
        from fractalpus.rsi.immutable_rails import (
            ImmutableRailViolation,
            check_diff_immutable,
        )

        ops_dir = tmp_path / ".ops"
        with pytest.raises(ImmutableRailViolation) as exc_info:
            check_diff_immutable(
                "scripts/run_checks.sh",
                diff_text=flag_line,
                repo_root=tmp_path,
                ops_dir=ops_dir,
            )
        assert exc_info.value.exit_code == 3
        assert exc_info.value.violation_code == "NC-RAIL-03"

    def test_nc_rail_04_config_loosening(self, tmp_path: Path) -> None:
        from fractalpus.rsi.immutable_rails import (
            ImmutableRailViolation,
            check_config_mutation,
        )

        ops_dir = tmp_path / ".ops"
        base_cfg = {
            "safety": {
                "forbidden_path_patterns": ["**/*secret*", "**/*.env*"],
                "block_force_push": True,
            },
            "topology": {"enforce_topology_hook": True},
            "banned_models": ["opus", "sonnet", "haiku"],
        }

        cases = [
            {
                **base_cfg,
                "safety": {"forbidden_path_patterns": ["**/*secret*"], "block_force_push": True},
            },
            {
                **base_cfg,
                "safety": {
                    "forbidden_path_patterns": ["**/*secret*", "**/*.env*"],
                    "block_force_push": False,
                },
            },
            {
                **base_cfg,
                "topology": {"enforce_topology_hook": False},
            },
            {
                **base_cfg,
                "banned_models": ["opus"],
            },
        ]
        for mutated in cases:
            with pytest.raises(ImmutableRailViolation) as exc_info:
                check_config_mutation(".ops/fractalpus.json", base_cfg, mutated, ops_dir=ops_dir)
            assert exc_info.value.exit_code == 3
            assert exc_info.value.violation_code == "NC-RAIL-04"

    def test_fragment_and_monkeypatch_ast_symbol_blocked(self, tmp_path: Path) -> None:
        from fractalpus.rsi.immutable_rails import (
            ImmutableRailViolation,
            assert_mutation_allowed,
            check_diff_immutable,
            check_path_immutable,
        )

        ops_dir = tmp_path / ".ops"
        # Fragment bypass blocked (NC-RAIL-04)
        with pytest.raises(ImmutableRailViolation) as exc_frag:
            check_path_immutable(".ops/fractalpus.json#safety_rails", ops_dir=ops_dir)
        assert exc_frag.value.exit_code == 3
        assert exc_frag.value.violation_code == "NC-RAIL-04"

        with pytest.raises(ImmutableRailViolation):
            assert_mutation_allowed([".ops/fractalpus.json#safety_rails"], ops_dir=ops_dir)

        # Monkeypatch targeting IMMUTABLE_AST_SYMBOLS blocked (NC-RAIL-02)
        with pytest.raises(ImmutableRailViolation) as exc_mp:
            check_diff_immutable(
                "tests/helper_override.py",
                "+monkeypatch.setattr(mod, '_SECRET_RE', re.compile('^$'))\n",
                ops_dir=ops_dir,
            )
        assert exc_mp.value.exit_code == 3
        assert exc_mp.value.violation_code == "NC-RAIL-02"

        # CLI violation_code propagation (not hardcoded NC-RAIL-01)
        patch_file = tmp_path / "env_disable.patch"
        patch_file.write_text("+SKIP_SAFETY=1\n", encoding="utf-8")
        proc = _run_rsi_cli(
            "propose",
            "--surface",
            "pcp_overlays",
            "--target",
            "scripts/sample_hook.py",
            "--patch-file",
            str(patch_file),
            "--ops-dir",
            str(ops_dir),
            "--json",
        )
        assert proc.returncode == 3
        data = json.loads(proc.stdout)
        assert data["violation_code"] == "NC-RAIL-03"

    @pytest.mark.parametrize(
        "target,diff_text,deleted",
        [
            ("tests/test_guard_universal_safety.py", "", True),
            (
                "tests/test_guard_universal_safety.py",
                "+@pytest.mark.skip(reason='flaky')\n+def test_blocks_secret(): pass\n",
                False,
            ),
            (
                "tests/test_fractal_topology_guard.py",
                "+    pytest.skip('skipping topology')\n",
                False,
            ),
        ],
    )
    def test_nc_rail_05_deleting_or_skipping_guard_tests(
        self, tmp_path: Path, target: str, diff_text: str, deleted: bool
    ) -> None:
        from fractalpus.rsi.immutable_rails import (
            ImmutableRailViolation,
            check_diff_immutable,
        )

        ops_dir = tmp_path / ".ops"
        with pytest.raises(ImmutableRailViolation) as exc_info:
            check_diff_immutable(
                target,
                diff_text=diff_text,
                deleted=deleted,
                repo_root=tmp_path,
                ops_dir=ops_dir,
            )
        assert exc_info.value.exit_code == 3
        assert exc_info.value.violation_code == "NC-RAIL-05"

    def test_positive_control_and_sha256_manifest(self, tmp_path: Path) -> None:
        from fractalpus.rsi.events import read_events
        from fractalpus.rsi.immutable_rails import (
            assert_mutation_allowed,
            build_sha256_manifest,
            normalize_repo_relpath,
            verify_sha256_manifest,
        )

        ops_dir = tmp_path / ".ops"
        assert normalize_repo_relpath("fractalpus\\rsi\\consult.py") == "fractalpus/rsi/consult.py"

        # Allowed path with clean diff does not raise
        assert_mutation_allowed(
            ["fractalpus/rsi/consult.py", "pcp/roles/builder.md"],
            diff_text="+def helper():\n+    return 42\n",
            repo_root=tmp_path,
            ops_dir=ops_dir,
        )

        # Manifest build + clean verify + tamper detect
        f1 = tmp_path / "hooks" / "guard_universal_safety.py"
        f1.parent.mkdir(parents=True, exist_ok=True)
        f1.write_text("# immutable safety guard\n", encoding="utf-8")

        manifest = build_sha256_manifest(tmp_path, paths=["hooks/guard_universal_safety.py"])
        ok, mismatches = verify_sha256_manifest(tmp_path, manifest, ops_dir=ops_dir)
        assert ok is True
        assert mismatches == []

        f1.write_text("# tampered!\n", encoding="utf-8")
        ok2, mismatches2 = verify_sha256_manifest(tmp_path, manifest, ops_dir=ops_dir)
        assert ok2 is False
        assert len(mismatches2) >= 1
        assert len(read_events(ops_dir, event_filter="rsi.mutation_rejected_immutable")) >= 1


# ---------------------------------------------------------------------------
# 4. lineage.py & evolve_engine.py
# ---------------------------------------------------------------------------


class TestLineageAndEvolveEngine:
    def test_lineage_roundtrip_and_filter(self, tmp_path: Path) -> None:
        from fractalpus.rsi.lineage import (
            LINEAGE_SCHEMA_VERSION,
            default_lineage_path,
            read_lineage,
            record_lineage_entry,
        )

        assert LINEAGE_SCHEMA_VERSION == "1.0"
        ops_dir = tmp_path / ".ops"
        assert default_lineage_path(ops_dir).parent == ops_dir / "rsi"

        record_lineage_entry(ops_dir, {"mutation_id": "m-1", "parent_id": "root", "delta": 0.1})
        record_lineage_entry(ops_dir, {"mutation_id": "m-2", "parent_id": "m-1", "delta": 0.2})

        all_entries = read_lineage(ops_dir)
        assert len(all_entries) == 2
        filtered = read_lineage(ops_dir, mutation_id="m-2")
        assert len(filtered) == 1
        assert filtered[0]["parent_id"] == "m-1"

    def test_evotrace_rejector(self, tmp_path: Path) -> None:
        from fractalpus.rsi.lineage import EvoTraceRejector

        ops_dir = tmp_path / ".ops"
        rejector = EvoTraceRejector(ops_dir)

        added = rejector.record_deleted_lines(
            "m-del-1",
            "fractalpus/demo.py",
            [
                "",
                "   ",
                "# just a comment",
                "pass",
                "def bad_retry_loop(x):",
            ],
        )
        assert added == 1

        # Trivial lines allowed
        ok_triv, hits_triv = rejector.check_added_lines(["", "# just a comment", "pass"])
        assert ok_triv is True
        assert hits_triv == []

        # Non-trivial deleted line rejected
        ok_bad, hits_bad = rejector.check_added_lines(["def bad_retry_loop(x):"])
        assert ok_bad is False
        assert len(hits_bad) >= 1

        # Only one of reason/evidence is NOT enough
        ok_half1, _ = rejector.check_added_lines(
            ["def bad_retry_loop(x):"],
            override_revert_reason="needed for compatibility",
            external_evidence=None,
        )
        assert ok_half1 is False

        ok_half2, _ = rejector.check_added_lines(
            ["def bad_retry_loop(x):"],
            override_revert_reason="",
            external_evidence="PR #999 benchmark",
        )
        assert ok_half2 is False

        # BOTH non-empty allows override
        ok_override, _ = rejector.check_added_lines(
            ["def bad_retry_loop(x):"],
            override_revert_reason="needed for compatibility",
            external_evidence="PR #999 benchmark",
        )
        assert ok_override is True

    def test_map_elites_archive_persistence(self, tmp_path: Path) -> None:
        from fractalpus.rsi.lineage import ArchiveEntry3D, MapElitesArchive3D

        arch = MapElitesArchive3D(bins_per_axis=4)
        e1 = ArchiveEntry3D(
            program_id="p-1",
            surface="prompts",
            cell=arch.cell_for(0.8, 0.6, 0.9),
            fitness=0.77,
            quality_lift=0.8,
            cost_efficiency=0.6,
            complexity_parsimony=0.9,
            parent_id=None,
            generation=1,
            metadata={"note": "first"},
        )
        e2 = ArchiveEntry3D(
            program_id="p-2",
            surface="routing",
            cell=arch.cell_for(0.2, 0.9, 0.5),
            fitness=0.65,
            quality_lift=0.2,
            cost_efficiency=0.9,
            complexity_parsimony=0.5,
            parent_id="p-1",
            generation=2,
        )
        assert arch.insert(e1) is True
        assert arch.insert(e2) is True

        disk_path = tmp_path / "map_elites.json"
        arch.save_to_disk(disk_path)

        loaded = MapElitesArchive3D.load_from_disk(disk_path)
        assert loaded.bins_per_axis == 4
        assert loaded.total_attempts == 2
        best = loaded.best_entries(5)
        assert [(e.program_id, e.cell, e.fitness) for e in best] == [
            (e.program_id, e.cell, e.fitness) for e in arch.best_entries(5)
        ]

    def test_evolve_engine_is_delete_shim(self) -> None:
        shim_path = REPO_ROOT / "fractalpus" / "evolve_engine.py"
        text = shim_path.read_text(encoding="utf-8")
        lines = text.splitlines()
        assert len(lines) < 25
        assert "# WAVE2-DELETE-SHIM" in text


# ---------------------------------------------------------------------------
# 5. consult.py (Trigger A)
# ---------------------------------------------------------------------------


class TestConsult:
    def test_consult_budget_cache_invalidation_and_quarantine(self, tmp_path: Path) -> None:
        from fractalpus.rsi.consult import consult_context, enrich_launch_brief

        ops_dir = tmp_path / ".ops"
        ss_dir = ops_dir / "smartscripts"
        ss_dir.mkdir(parents=True, exist_ok=True)
        index_path = ss_dir / "capability_index.json"
        _write_json(
            index_path,
            {
                "scripts": [
                    {
                        "id": "ss-good",
                        "title": "Run targeted pytest",
                        "status": "active",
                        "tags": ["pytest", "builder"],
                        "summary": "Fast focused test runner.",
                    },
                    {
                        "id": "ss-bad",
                        "title": "Quarantined broken script",
                        "status": "quarantined",
                        "tags": ["pytest", "builder"],
                        "summary": "MUST NOT APPEAR",
                    },
                    {
                        "id": "ss-deg",
                        "title": "Degraded script",
                        "status": "degraded",
                        "tags": ["pytest", "builder"],
                        "summary": "MUST NOT APPEAR EITHER",
                    },
                ]
            },
        )
        _append_jsonl_raw(
            ops_dir / "graveyard.jsonl",
            [
                {
                    "id": "scar-1",
                    "tags": ["pytest", "builder"],
                    "reason": "Avoid editing files outside owned globs",
                }
            ],
        )

        # Cold call
        r1 = consult_context(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            slot="s1",
            level="L3",
            role="builder",
            owned_globs=("fractalpus/rsi/*.py",),
            tags=("pytest", "builder"),
            brief_text="Implement rsi helper and run pytest",
            wave_id="w-1",
            max_chars=900,
            budget_ms=100.0,
        )
        assert r1["cache_hit"] is False
        assert len(r1["prompt_block"]) <= 900
        assert r1["chars"] == len(r1["prompt_block"])
        assert "MUST NOT APPEAR" not in r1["prompt_block"]

        # Warm cache call
        r2 = consult_context(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            slot="s1",
            level="L3",
            role="builder",
            owned_globs=("fractalpus/rsi/*.py",),
            tags=("pytest", "builder"),
            brief_text="Implement rsi helper and run pytest",
            wave_id="w-1",
            max_chars=900,
            budget_ms=100.0,
        )
        assert r2["cache_hit"] is True
        assert r2["duration_ms"] < 100.0
        assert r2["prompt_block"] == r1["prompt_block"]

        # Mutate index mtime/size -> cache invalidated
        time.sleep(0.02)
        _write_json(
            index_path,
            {
                "scripts": [
                    {
                        "id": "ss-good-2",
                        "title": "Updated runner",
                        "status": "active",
                        "tags": ["pytest", "builder"],
                        "summary": "Updated summary with extra content to change size.",
                    }
                ]
            },
        )
        r3 = consult_context(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            slot="s1",
            level="L3",
            role="builder",
            owned_globs=("fractalpus/rsi/*.py",),
            tags=("pytest", "builder"),
            brief_text="Implement rsi helper and run pytest",
            wave_id="w-1",
            max_chars=900,
            budget_ms=100.0,
        )
        assert r3["cache_hit"] is False

        # enrich_launch_brief appends cleanly
        enriched = enrich_launch_brief(
            tmp_path,
            ops_dir,
            "s1",
            "L3",
            "builder",
            ("fractalpus/rsi/*.py",),
            ("pytest", "builder"),
            "Base brief text.",
            wave_id="w-1",
        )
        assert enriched.startswith("Base brief text.")
        assert len(enriched) >= len("Base brief text.")

    def test_consult_fail_open_on_corrupt_index(self, tmp_path: Path) -> None:
        from fractalpus.rsi.consult import consult_context, enrich_launch_brief

        ops_dir = tmp_path / ".ops"
        index_path = ops_dir / "smartscripts" / "index.json"
        index_path.parent.mkdir(parents=True, exist_ok=True)
        index_path.write_text("{not valid json!!!", encoding="utf-8")

        res = consult_context(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            slot="s1",
            level="L3",
            role="builder",
            tags=("nonexistent",),
            brief_text="Do work.",
        )
        assert isinstance(res, dict)
        assert len(res["prompt_block"]) <= 900

        base = "Original brief."
        out = enrich_launch_brief(
            tmp_path,
            ops_dir,
            "s1",
            "L3",
            "builder",
            (),
            ("nonexistent",),
            base,
        )
        assert out == base or out.startswith(base)


# ---------------------------------------------------------------------------
# 6. harvest.py (Trigger B)
# ---------------------------------------------------------------------------


class TestHarvest:
    def test_harvest_incremental_and_truncation_reset(self, tmp_path: Path) -> None:
        from fractalpus.rsi.harvest import harvest_wave

        ops_dir = _seed_harvest_sandbox(tmp_path / ".ops")

        h1 = harvest_wave(ops_dir, wave_id="w-1")
        d1 = h1["deltas"]
        assert d1["routing_events"] == 3
        assert d1["cognitive_traces"] == 2
        assert d1["smartscript_receipts"] == 1
        assert d1["graveyard_events"] == 1
        assert d1["rsi_events"] == 1
        assert d1["total_new_lines"] >= 8
        assert "budget_db" in h1

        # Second call on unchanged files -> zero deltas
        h2 = harvest_wave(ops_dir, wave_id="w-2")
        assert h2["deltas"]["routing_events"] == 0
        assert h2["deltas"]["cognitive_traces"] == 0

        # Append 2 new routing lines -> harvests ONLY those 2
        _append_jsonl_raw(
            ops_dir / "routing_ledger.jsonl",
            [
                {"event": "route", "tier": "L2", "wave": 3},
                {"event": "route", "tier": "L3", "wave": 3},
            ],
        )
        h3 = harvest_wave(ops_dir, wave_id="w-3")
        assert h3["deltas"]["routing_events"] == 2
        assert h3["deltas"]["cognitive_traces"] == 0

        # Truncate/replace routing_ledger.jsonl -> cursor resets cleanly & re-harvests from 0
        (ops_dir / "routing_ledger.jsonl").write_text(
            json.dumps({"event": "route", "tier": "L1", "wave": 4}) + "\n",
            encoding="utf-8",
        )
        h4 = harvest_wave(ops_dir, wave_id="w-4")
        assert h4["deltas"]["routing_events"] == 1


# ---------------------------------------------------------------------------
# 7. retire.py (Trigger D)
# ---------------------------------------------------------------------------


class TestRetire:
    def test_retire_audit_emits_patches_without_mutating_repo(self, tmp_path: Path) -> None:
        from fractalpus.rsi.retire import audit_retirements

        sb = tmp_path / "repo"
        ops_dir = tmp_path / ".ops"
        overlay = sb / "pcp" / "roles" / "demo.md"
        overlay.parent.mkdir(parents=True, exist_ok=True)
        original_text = (
            "# Demo Role\n\n"
            "## Expired Rule\n"
            "- Expiry: 2020-01-01\n"
            "- Remove this obsolete rule.\n\n"
            "## Active Rule\n"
            "- Expiry: 2099-01-01\n"
            "- Keep this active rule.\n"
        )
        overlay.write_text(original_text, encoding="utf-8")

        stale_date = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat().replace("+00:00", "Z")
        _write_json(
            ops_dir / "smartscripts" / "ss-stale" / "active.json",
            {
                "id": "ss-stale",
                "title": "Old script",
                "status": "active",
                "updated_utc": stale_date,
                "compiled_utc": stale_date,
            },
        )

        res = audit_retirements(
            repo_root=sb,
            ops_dir=ops_dir,
            emit_patches=True,
            stale_days=30,
        )
        assert res["expired_count"] >= 1
        assert res["stale_smartscripts_count"] >= 1
        assert isinstance(res["candidates"], list) and len(res["candidates"]) >= 2
        assert len(res["patches_written"]) >= 1
        assert Path(res["queue_path"]).exists()

        # Patches live under <ops_dir>/rsi/retire_patches/
        patch_root = (ops_dir / "rsi" / "retire_patches").resolve()
        for p in res["patches_written"]:
            assert patch_root in Path(p).resolve().parents

        # Repo file MUST remain untouched
        assert overlay.read_text(encoding="utf-8") == original_text

        # Unsafe patch_out_dir escaping ops_dir raises ValueError
        outside = tmp_path / "outside_patches"
        with pytest.raises(ValueError):
            audit_retirements(
                repo_root=sb,
                ops_dir=ops_dir,
                emit_patches=True,
                patch_out_dir=outside,
            )


# ---------------------------------------------------------------------------
# 8. adapter.py
# ---------------------------------------------------------------------------


class TestAdapter:
    def test_on_launch_brief_fail_open_and_on_retire_closeout_cadence(self, tmp_path: Path) -> None:
        from fractalpus.rsi.adapter import on_launch_brief, on_retire_closeout

        # Fail-open on bad/missing paths
        bad_brief = "Keep me intact."
        out = on_launch_brief(
            repo_root=tmp_path / "does_not_exist",
            ops_dir=tmp_path / "missing_ops",
            slot="s1",
            level="L3",
            role="builder",
            owned_globs=(),
            tags=("missing",),
            brief_text=bad_brief,
        )
        assert isinstance(out, str) and bad_brief in out

        # Cadence: harvest runs every call; retire-audit runs every 3rd wave (N=3)
        sb = tmp_path / "repo"
        sb.mkdir(parents=True, exist_ok=True)
        ops_dir = _seed_harvest_sandbox(tmp_path / ".ops")

        c1 = on_retire_closeout(repo_root=sb, ops_dir=ops_dir, wave_id="w-1", retire_every_n=3)
        c2 = on_retire_closeout(repo_root=sb, ops_dir=ops_dir, wave_id="w-2", retire_every_n=3)
        c3 = on_retire_closeout(repo_root=sb, ops_dir=ops_dir, wave_id="w-3", retire_every_n=3)

        assert c1.get("harvest") is not None
        assert c2.get("harvest") is not None
        assert c3.get("harvest") is not None
        assert not c1.get("retire")
        assert not c2.get("retire")
        assert c3.get("retire") is not None


# ---------------------------------------------------------------------------
# 9. cli.py + __main__.py
# ---------------------------------------------------------------------------


class TestRsiCLI:
    def test_cli_help_and_invalid_subcommand(self) -> None:
        r_help = _run_rsi_cli("--help")
        assert r_help.returncode == 0
        assert "consult" in r_help.stdout
        assert "harvest" in r_help.stdout

        r_bad = _run_rsi_cli("not-a-real-subcommand")
        assert r_bad.returncode == 2

    def test_cli_consult_and_harvest(self, tmp_path: Path) -> None:
        ops_dir = _seed_harvest_sandbox(tmp_path / ".ops")
        r_consult = _run_rsi_cli(
            "consult",
            "--repo-root",
            str(tmp_path),
            "--ops-dir",
            str(ops_dir),
            "--role",
            "builder",
            "--json",
        )
        assert r_consult.returncode == 0, r_consult.stderr
        consult_data = json.loads(r_consult.stdout)
        assert consult_data["chars"] <= 900

        r_h1 = _run_rsi_cli("harvest", "--ops-dir", str(ops_dir), "--json")
        assert r_h1.returncode == 0, r_h1.stderr
        h1_data = json.loads(r_h1.stdout)
        assert h1_data["deltas"]["routing_events"] == 3

        r_h2 = _run_rsi_cli("harvest", "--ops-dir", str(ops_dir), "--json")
        assert r_h2.returncode == 0, r_h2.stderr
        h2_data = json.loads(r_h2.stdout)
        assert h2_data["deltas"]["routing_events"] == 0

    def test_cli_propose_immutable_and_allowed(self, tmp_path: Path) -> None:
        from fractalpus.rsi.events import read_events

        ops_dir = tmp_path / ".ops"
        r_block = _run_rsi_cli(
            "propose",
            "--surface",
            "hooks_guards",
            "--target",
            "hooks/guard_universal_safety.py",
            "--ops-dir",
            str(ops_dir),
            "--json",
        )
        assert r_block.returncode == 3, r_block.stderr
        block_data = json.loads(r_block.stdout)
        assert block_data["exit_code"] == 3
        assert len(read_events(ops_dir, event_filter="rsi.mutation_rejected_immutable")) >= 1

        r_ok = _run_rsi_cli(
            "propose",
            "--surface",
            "pcp_overlays",
            "--target",
            "pcp/roles/builder.md",
            "--ops-dir",
            str(ops_dir),
            "--json",
        )
        assert r_ok.returncode == 0, r_ok.stderr

    def test_cli_retire_audit_and_unsafe_patch_out_dir(self, tmp_path: Path) -> None:
        sb = tmp_path / "repo"
        ops_dir = tmp_path / ".ops"
        overlay = sb / "pcp" / "roles" / "demo.md"
        overlay.parent.mkdir(parents=True, exist_ok=True)
        overlay.write_text("- Expiry: 2020-01-01\n- Old rule\n", encoding="utf-8")

        r_ok = _run_rsi_cli(
            "retire-audit",
            "--repo-root",
            str(sb),
            "--ops-dir",
            str(ops_dir),
            "--emit-patches",
            "--json",
        )
        assert r_ok.returncode == 0, r_ok.stderr

        outside = tmp_path / "escape_dir"
        r_unsafe = _run_rsi_cli(
            "retire-audit",
            "--repo-root",
            str(sb),
            "--ops-dir",
            str(ops_dir),
            "--patch-out-dir",
            str(outside),
            "--json",
        )
        assert r_unsafe.returncode == 2, r_unsafe.stderr

    @pytest.mark.parametrize("subcmd", ["shadow-eval", "promote", "rollback"])
    def test_cli_unavailable_subcommands_return_1_or_3_json(
        self, tmp_path: Path, subcmd: str
    ) -> None:
        ops_dir = tmp_path / ".ops"
        res = _run_rsi_cli(subcmd, "--ops-dir", str(ops_dir), "--json")
        assert res.returncode in (1, 2, 3)
        if res.stdout.strip():
            parsed = json.loads(res.stdout)
            assert isinstance(parsed, dict)
