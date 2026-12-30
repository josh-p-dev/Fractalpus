"""End-to-end tests for RSI friction-to-gate synthesizer and its CLI command."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands, rsi_gate_synth_cmd
from fractalpus.rsi.friction_gate_synthesizer import (
    DEFAULT_STALE_LOCK_AGE_SECONDS,
    FrictionEvent,
    PreMergeGateSpec,
    classify_failure_family,
    cluster_friction_events,
    iter_friction_events,
    load_gate_specs,
    prune_gates,
    run_gate_checks,
    sanitize_public_text,
    synthesize_pre_merge_gates,
)


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> Path:
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")
    return path


def _make_gate(
    *,
    gate_id: str,
    family: str,
    check_kind: str | None = None,
    target_globs: tuple[str, ...] = ("**/*.py",),
    created_at_utc: str = "2026-12-01T00:00:00Z",
    expires_at_utc: str = "2026-12-15T00:00:00Z",
    expires_after_waves: int = 5,
    created_wave: int = 1,
    status: str = "active",
    superseded_by: str | None = None,
    check_config: dict[str, object] | None = None,
) -> PreMergeGateSpec:
    return PreMergeGateSpec(
        gate_id=gate_id,
        family=family,
        reason=f"Guard against recurring {family} friction.",
        created_at_utc=created_at_utc,
        expires_at_utc=expires_at_utc,
        expires_after_waves=expires_after_waves,
        created_wave=created_wave,
        status=status,
        superseded_by=superseded_by,
        evidence_count=2,
        mast_tags=("FM-2.1",),
        target_globs=target_globs,
        check_kind=check_kind or family,
        check_config=check_config or {},
    )


def test_multi_source_streaming_ingestion_including_large_jsonl(tmp_path: Path) -> None:
    done_json = tmp_path / "DONE.json"
    done_json.write_text(
        json.dumps(
            {
                "status": "failed",
                "summary": "ModuleNotFoundError: No module named 'scripts.legacy_helper' in wheel build",
                "mast_tag": "FM-1.1",
                "timestamp_utc": "2026-12-20T10:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    events_jsonl = _write_jsonl(
        tmp_path / "events.jsonl",
        [
            {
                "event": "failure",
                "message": "JSONDecodeError after NUL byte corruption \\x00 in state.json",
                "mast_tag": "FM-2.3",
                "timestamp_utc": "2026-12-20T11:00:00Z",
            },
            {
                "event": "failure",
                "message": "Stale lock contention on .ops/run.lock blocking merge",
                "mast_tag": "FM-1.4",
                "timestamp_utc": "2026-12-20T11:05:00Z",
            },
        ],
    )

    pr_log = tmp_path / "pr_failure.log"
    pr_log.write_text(
        "INFO starting checks\n"
        "ERROR orphan module detected: fractalpus/unused_widget.py has no references\n"
        "FAIL wheel import drift: from scripts.old_tool import run\n",
        encoding="utf-8",
    )

    graveyard_jsonl = _write_jsonl(
        tmp_path / "graveyard.jsonl",
        [
            {
                "scar_id": "scar-001",
                "failure": "Repeated stale lock contention on dispatcher.lock",
                "mast_tag": "FM-1.4",
                "timestamp_utc": "2026-12-20T12:00:00Z",
            }
        ],
    )

    large_jsonl = tmp_path / "large_events.jsonl"
    total_large_lines = 2600
    with large_jsonl.open("w", encoding="utf-8") as fh:
        for idx in range(total_large_lines):
            fh.write(
                json.dumps(
                    {
                        "message": f"Stale lock contention on shard_{idx}.lock",
                        "mast_tag": "FM-1.4",
                        "timestamp_utc": "2026-12-20T13:00:00Z",
                    }
                )
                + "\n"
            )

    events = list(
        iter_friction_events([done_json, events_jsonl, pr_log, graveyard_jsonl, large_jsonl])
    )
    large_events = [e for e in events if str(large_jsonl) in str(e.source_ref) or "shard_" in e.message]
    assert len(large_events) == total_large_lines
    assert len(events) >= total_large_lines + 4


def test_clustering_known_families_and_novel_mast_family() -> None:
    events = [
        FrictionEvent(
            source_kind="log",
            source_ref="a.log",
            family=classify_failure_family("from scripts.foo import bar")[0],
            mast_tag="FM-1.1",
            message="from scripts.foo import bar",
            target_globs=("**/*.py",),
            timestamp_utc="2026-12-20T01:00:00Z",
            signature="sig-wheel",
        ),
        FrictionEvent(
            source_kind="log",
            source_ref="b.log",
            family=classify_failure_family("wheel import drift via import scripts.baz")[0],
            mast_tag="FM-1.1",
            message="wheel import drift via import scripts.baz",
            target_globs=("**/*.py",),
            timestamp_utc="2026-12-20T02:00:00Z",
            signature="sig-wheel",
        ),
        FrictionEvent(
            source_kind="jsonl",
            source_ref="c.jsonl",
            family=classify_failure_family("nul byte corruption \\x00 in manifest.json")[0],
            mast_tag="FM-2.1",
            message="nul byte corruption \\x00 in manifest.json",
            target_globs=("**/*.json",),
            timestamp_utc="2026-12-20T03:00:00Z",
            signature="sig-nul",
        ),
        FrictionEvent(
            source_kind="jsonl",
            source_ref="d.jsonl",
            family=classify_failure_family("stale lock contention on run.lock")[0],
            mast_tag="FM-1.4",
            message="stale lock contention on run.lock",
            target_globs=("**/*.lock",),
            timestamp_utc="2026-12-20T04:00:00Z",
            signature="sig-lock",
        ),
        FrictionEvent(
            source_kind="jsonl",
            source_ref="e.jsonl",
            family=classify_failure_family("orphan module fractalpus/dead.py unreferenced")[0],
            mast_tag="FM-2.2",
            message="orphan module fractalpus/dead.py unreferenced",
            target_globs=("fractalpus/**/*.py",),
            timestamp_utc="2026-12-20T05:00:00Z",
            signature="sig-orphan",
        ),
    ]

    novel_family, novel_check_kind, _novel_sig = classify_failure_family(
        "unexpected quantum desync in telemetry relay", mast_tag="FM-3.2"
    )
    assert novel_family.startswith("mast_")
    assert novel_check_kind == "pattern_forbidden"

    events.extend(
        [
            FrictionEvent(
                source_kind="jsonl",
                source_ref="f.jsonl",
                family=novel_family,
                mast_tag="FM-3.2",
                message="unexpected quantum desync in telemetry relay",
                target_globs=("fractalpus/**/*.py",),
                timestamp_utc="2026-12-20T06:00:00Z",
                signature="sig-novel",
            ),
            FrictionEvent(
                source_kind="jsonl",
                source_ref="g.jsonl",
                family=novel_family,
                mast_tag="FM-3.2",
                message="unexpected quantum desync in telemetry relay",
                target_globs=("fractalpus/**/*.py",),
                timestamp_utc="2026-12-20T07:00:00Z",
                signature="sig-novel",
            ),
        ]
    )

    clusters = cluster_friction_events(events, min_occurrences=1)
    families = {c.family for c in clusters}
    assert "wheel_import_drift" in families
    assert "nul_corruption" in families
    assert "lock_contention" in families
    assert "orphan_module" in families
    assert novel_family in families


def test_deterministic_gate_id_synthesis(tmp_path: Path) -> None:
    events_path = _write_jsonl(
        tmp_path / "events.jsonl",
        [
            {
                "message": "from scripts.helper import main failed in wheel",
                "mast_tag": "FM-1.1",
                "timestamp_utc": "2026-12-20T00:00:00Z",
            },
            {
                "message": "from scripts.helper import main failed in wheel",
                "mast_tag": "FM-1.1",
                "timestamp_utc": "2026-12-20T00:10:00Z",
            },
        ],
    )
    fixed_now = "2026-12-25T12:00:00Z"

    first = synthesize_pre_merge_gates(
        [events_path],
        min_occurrences=2,
        now_utc=fixed_now,
        current_wave=3,
    )
    second = synthesize_pre_merge_gates(
        [events_path],
        min_occurrences=2,
        now_utc=fixed_now,
        current_wave=3,
    )

    first_ids = [g["gate_id"] for g in first["gates"]]
    second_ids = [g["gate_id"] for g in second["gates"]]
    assert len(first_ids) >= 1
    assert first_ids == second_ids


def test_expiry_and_supersession_pruning() -> None:
    gates = [
        _make_gate(
            gate_id="gate-expired-ts",
            family="nul_corruption",
            created_at_utc="2026-11-01T00:00:00Z",
            expires_at_utc="2026-11-10T00:00:00Z",
            created_wave=1,
            expires_after_waves=20,
        ),
        _make_gate(
            gate_id="gate-expired-wave",
            family="lock_contention",
            created_at_utc="2026-12-01T00:00:00Z",
            expires_at_utc="2026-12-30T00:00:00Z",
            created_wave=2,
            expires_after_waves=5,
        ),
        _make_gate(
            gate_id="gate-explicit-superseded",
            family="orphan_module",
            created_at_utc="2026-12-01T00:00:00Z",
            expires_at_utc="2026-12-30T00:00:00Z",
            created_wave=6,
            expires_after_waves=10,
            superseded_by="gate-newer",
        ),
        _make_gate(
            gate_id="gate-older-same-scope",
            family="wheel_import_drift",
            target_globs=("fractalpus/**/*.py",),
            created_at_utc="2026-12-01T00:00:00Z",
            expires_at_utc="2026-12-30T00:00:00Z",
            created_wave=5,
            expires_after_waves=10,
        ),
        _make_gate(
            gate_id="gate-newer-same-scope",
            family="wheel_import_drift",
            target_globs=("fractalpus/**/*.py",),
            created_at_utc="2026-12-10T00:00:00Z",
            expires_at_utc="2026-12-31T00:00:00Z",
            created_wave=6,
            expires_after_waves=10,
        ),
    ]

    report = prune_gates(gates, now_utc="2026-12-15T00:00:00Z", current_wave=7)
    active_ids = {g.gate_id for g in report.active}
    pruned_ids = {g.gate_id for g in report.pruned}

    assert active_ids == {"gate-newer-same-scope"}
    assert pruned_ids == {
        "gate-expired-ts",
        "gate-expired-wave",
        "gate-explicit-superseded",
        "gate-older-same-scope",
    }
    assert report.expired_count == 2
    assert report.superseded_count == 2
    assert report.active_count == 1


def test_run_gate_checks_wheel_import_drift(tmp_path: Path) -> None:
    gate = _make_gate(
        gate_id="g-wheel",
        family="wheel_import_drift",
        check_kind="wheel_import_drift",
        target_globs=("**/*.py",),
    )
    bad_file = tmp_path / "pkg" / "bad.py"
    bad_file.parent.mkdir(parents=True, exist_ok=True)
    bad_file.write_text("from scripts.foo import bar\n", encoding="utf-8")

    fail_report = run_gate_checks([gate], tmp_path)
    assert not fail_report.passed
    assert fail_report.total_violations >= 1

    bad_file.write_text("from fractalpus.foo import bar\n", encoding="utf-8")
    pass_report = run_gate_checks([gate], tmp_path)
    assert pass_report.passed
    assert pass_report.total_violations == 0


def test_run_gate_checks_nul_corruption(tmp_path: Path) -> None:
    gate = _make_gate(
        gate_id="g-nul",
        family="nul_corruption",
        check_kind="nul_corruption",
        target_globs=("**/*.json",),
    )
    json_file = tmp_path / "state.json"
    json_file.write_bytes(b'{"ok": true}\x00')

    fail_report = run_gate_checks([gate], tmp_path)
    assert not fail_report.passed
    assert fail_report.total_violations >= 1

    json_file.write_bytes(b'{"ok": true}\n')
    pass_report = run_gate_checks([gate], tmp_path)
    assert pass_report.passed
    assert pass_report.total_violations == 0


def test_run_gate_checks_lock_contention(tmp_path: Path) -> None:
    gate = _make_gate(
        gate_id="g-lock",
        family="lock_contention",
        check_kind="lock_contention",
        target_globs=("**/*.lock",),
    )
    lock_file = tmp_path / ".ops" / "worker.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    lock_file.write_text("pid=9999\n", encoding="utf-8")

    old_mtime = time.time() - (DEFAULT_STALE_LOCK_AGE_SECONDS + 600)
    os.utime(lock_file, (old_mtime, old_mtime))

    fail_report = run_gate_checks([gate], tmp_path, stale_lock_age_seconds=DEFAULT_STALE_LOCK_AGE_SECONDS)
    assert not fail_report.passed
    assert fail_report.total_violations >= 1

    now = time.time()
    os.utime(lock_file, (now, now))
    fresh_report = run_gate_checks([gate], tmp_path, stale_lock_age_seconds=DEFAULT_STALE_LOCK_AGE_SECONDS)
    assert fresh_report.passed
    assert fresh_report.total_violations == 0


def test_run_gate_checks_orphan_module(tmp_path: Path) -> None:
    gate = _make_gate(
        gate_id="g-orphan",
        family="orphan_module",
        check_kind="orphan_module",
        target_globs=("fractalpus/**/*.py",),
    )
    pkg = tmp_path / "fractalpus"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    orphan = pkg / "orphan_demo.py"
    orphan.write_text("def hello() -> str:\n    return 'hi'\n", encoding="utf-8")

    fail_report = run_gate_checks([gate], tmp_path)
    assert not fail_report.passed
    assert fail_report.total_violations >= 1

    # Case 1: referenced by another module.
    caller = pkg / "caller.py"
    caller.write_text("from fractalpus.orphan_demo import hello\n", encoding="utf-8")
    ref_report = run_gate_checks([gate], tmp_path)
    assert ref_report.passed

    # Case 2: unreferenced, but exports COMMAND_SPEC.
    caller.unlink()
    orphan.write_text("COMMAND_SPEC = {'name': 'demo'}\n", encoding="utf-8")
    spec_report = run_gate_checks([gate], tmp_path)
    assert spec_report.passed


def test_public_private_airlock_sanitization(tmp_path: Path) -> None:
    win_user_prefix = "C:" + "\\Users\\" + "alice"
    linux_home_prefix = "/ho" + "me/" + "bob"
    gh_token = "ghp_" + "1234567890abcdef"
    sk_token = "sk-" + "abcdef1234567890"
    raw = (
        f"Failed at {win_user_prefix}\\secret\\file.py and {linux_home_prefix}/work/app.py "
        r"and D:\Fractalpus\private\notes.txt with "
        f"{gh_token} {sk_token} Bearer eyJabc123456"
    )
    sanitized = sanitize_public_text(raw)
    for forbidden in (
        f"{win_user_prefix}\\secret",
        f"{linux_home_prefix}/work",
        r"D:\Fractalpus\private",
        gh_token,
        sk_token,
        "eyJabc123456",
    ):
        assert forbidden not in sanitized

    events_path = _write_jsonl(
        tmp_path / "airlock.jsonl",
        [
            {"message": raw, "mast_tag": "FM-1.1", "timestamp_utc": "2026-12-20T00:00:00Z"},
            {"message": raw, "mast_tag": "FM-1.1", "timestamp_utc": "2026-12-20T00:01:00Z"},
        ],
    )
    payload = synthesize_pre_merge_gates(
        [events_path],
        min_occurrences=2,
        now_utc="2026-12-20T01:00:00Z",
    )
    blob = json.dumps(payload)
    for forbidden in (
        "alice",
        "bob",
        "ghp_1234567890abcdef",
        "sk-abcdef1234567890",
        "eyJabc123456",
    ):
        assert forbidden not in blob


def test_cli_entrypoint_and_command_discovery(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    commands = discover_commands()
    assert "rsi-gate-synth" in commands

    events_path = _write_jsonl(
        tmp_path / "events.jsonl",
        [
            {
                "message": "from scripts.old_mod import x caused wheel import drift",
                "mast_tag": "FM-1.1",
                "timestamp_utc": "2026-12-20T00:00:00Z",
            },
            {
                "message": "from scripts.old_mod import y caused wheel import drift",
                "mast_tag": "FM-1.1",
                "timestamp_utc": "2026-12-20T00:05:00Z",
            },
        ],
    )
    gates_file = tmp_path / "gates.json"

    rc = rsi_gate_synth_cmd.main(
        [
            "synthesize",
            "--source",
            str(events_path),
            "--output",
            str(gates_file),
            "--now-utc",
            "2026-12-20T01:00:00Z",
            "--json",
        ]
    )
    assert rc == 0
    assert gates_file.is_file()
    synth_out = json.loads(capsys.readouterr().out)
    assert synth_out

    # Save a clean wheel gate for check + prune testing.
    target_root = tmp_path / "repo"
    (target_root / "pkg").mkdir(parents=True, exist_ok=True)
    bad_py = target_root / "pkg" / "bad.py"
    bad_py.write_text("from scripts.foo import bar\n", encoding="utf-8")

    rc_fail = rsi_gate_synth_cmd.main(
        [
            "check",
            "--gates-file",
            str(gates_file),
            "--target-root",
            str(target_root),
            "--strict",
            "--json",
        ]
    )
    assert rc_fail == 1
    _ = json.loads(capsys.readouterr().out)

    bad_py.write_text("from fractalpus.foo import bar\n", encoding="utf-8")
    rc_pass = rsi_gate_synth_cmd.main(
        [
            "check",
            "--gates-file",
            str(gates_file),
            "--target-root",
            str(target_root),
            "--strict",
            "--json",
        ]
    )
    assert rc_pass == 0
    _ = json.loads(capsys.readouterr().out)

    rc_prune = rsi_gate_synth_cmd.main(
        [
            "prune",
            "--gates-file",
            str(gates_file),
            "--current-wave",
            "10",
            "--write-back",
            "--json",
        ]
    )
    assert rc_prune == 0
    prune_out = json.loads(capsys.readouterr().out)
    assert prune_out
    assert load_gate_specs(gates_file) == []
