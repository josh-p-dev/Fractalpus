"""Tests for P39-3 Cross-Shift Friction Harvesting, Scar-to-Gate Compilation, and Pruning."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fractalpus.rsi.harvest import (
    CROSS_SHIFT_SCARS_REL,
    harvest_cross_shift_friction,
    harvest_wave,
    prune_expired_harvested_scars,
)
from fractalpus.rsi.scar_compiler import (
    COMPILED_GUARDS_RELPATH,
    COMPILED_RULES_RELPATH,
    PRUNING_RECEIPTS_RELPATH,
    CompiledScarRule,
    compile_rule_to_guard_descriptor,
    distill_cross_shift_scars,
    evaluate_compiled_scar_rules,
    prune_compiled_scars_and_guards,
)


def _append_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")


# ---------------------------------------------------------------------------
# 1. Cross-Shift Friction Harvesting & harvest_wave Integration
# ---------------------------------------------------------------------------


def test_harvest_cross_shift_friction_dedup_provenance_and_idempotency(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    # Shift 1: seed cognitive_traces, smartscripts/exec_receipts, ci_friction, upgrade_friction
    _append_jsonl(
        ops_dir / "cognitive_traces.jsonl",
        [
            {
                "ts_utc": "2026-12-01T10:00:00Z",
                "level": "error",
                "error_type": "ShellInjectionError",
                "title": "Unsafe subprocess shell=True in hooks",
                "symptom": "subprocess.run called with shell=True",
                "counterexample": "subprocess.run(cmd, shell=True)",
                "affected_paths": ["hooks/bad.py"],
                "severity": "P1",
            }
        ],
    )
    _append_jsonl(
        ops_dir / "smartscripts" / "exec_receipts.jsonl",
        [
            {
                "ts_utc": "2026-12-01T10:05:00Z",
                "exit_code": 1,
                "skill_id": "upgrade_deps",
                "title": "Upgrade lockfile drift",
                "symptom": "pip lockfile mismatch during upgrade",
                "affected_paths": ["pyproject.toml"],
            }
        ],
    )
    _append_jsonl(
        ops_dir / "ci_friction.jsonl",
        [
            {
                "ts_utc": "2026-12-01T10:10:00Z",
                "title": "Ruff lint failure on unused import",
                "symptom": "F401 unused import in CI",
                "affected_paths": ["fractalpus/cli.py"],
            }
        ],
    )
    _append_jsonl(
        ops_dir / "upgrade_friction.jsonl",
        [
            {
                "ts_utc": "2026-12-01T10:15:00Z",
                "title": "Schema migration timeout",
                "symptom": "migration exceeded timeout",
                "affected_paths": ["fractalpus/rsi/harvest.py"],
            }
        ],
    )

    res1 = harvest_cross_shift_friction(
        ops_dir,
        shift_id="shift-1",
        wave_id="rev60",
        wave_index=60,
    )
    assert res1["schema_version"] == "1.0"
    assert res1["shift_id"] == "shift-1"
    assert res1["wave_id"] == "rev60"
    assert res1["dry_run"] is False
    assert res1["active_scars_count"] >= 4
    assert (ops_dir / CROSS_SHIFT_SCARS_REL).is_file()

    # Re-harvest unchanged files -> idempotent, no double-counting of exact same receipt_digest
    res1_repeat = harvest_cross_shift_friction(
        ops_dir,
        shift_id="shift-1",
        wave_id="rev60",
        wave_index=60,
    )
    counts_before = {s["scar_id"]: s["occurrence_count"] for s in res1["scars"]}
    counts_after = {s["scar_id"]: s["occurrence_count"] for s in res1_repeat["scars"]}
    assert counts_after == counts_before

    # Shift 2: same recurring cognitive error appears again with a new timestamp/receipt
    _append_jsonl(
        ops_dir / "cognitive_traces.jsonl",
        [
            {
                "ts_utc": "2026-12-02T11:00:00Z",
                "level": "error",
                "error_type": "ShellInjectionError",
                "title": "Unsafe subprocess shell=True in hooks",
                "symptom": "subprocess.run called with shell=True",
                "counterexample": "subprocess.run(cmd, shell=True)",
                "affected_paths": ["hooks/bad.py"],
                "severity": "P1",
            }
        ],
    )

    res2 = harvest_cross_shift_friction(
        ops_dir,
        shift_id="shift-2",
        wave_id="rev61",
        wave_index=61,
    )
    matching = [
        s for s in res2["scars"] if "shell=True" in s["title"] or "hooks/bad.py" in s["affected_paths"]
    ]
    assert len(matching) == 1
    scar = matching[0]
    assert scar["scar_id"].startswith("xshift-")
    assert scar["fingerprint"].startswith("sha256:")
    assert scar["occurrence_count"] == 2
    assert scar["source_shifts"] == ["shift-1", "shift-2"]
    assert len(scar["evidence_receipts"]) >= 2
    assert all("receipt_digest" in ev and "source_file" in ev for ev in scar["evidence_receipts"])
    assert scar["reason"]
    assert scar["expires_after_waves"] > 0
    assert scar["expires_at_utc"]


def test_harvest_wave_with_distill_cross_shift_preserves_existing_fields(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    _append_jsonl(
        ops_dir / "cognitive_traces.jsonl",
        [
            {
                "ts_utc": "2026-12-03T09:00:00Z",
                "level": "error",
                "title": "Bare except in hook",
                "symptom": "bare except hides KeyboardInterrupt",
                "counterexample": "try:\n    x()\nexcept:\n    pass",
                "affected_paths": ["hooks/bad.py"],
            }
        ],
    )

    snap = harvest_wave(
        ops_dir,
        wave_id="rev62",
        distill_cross_shift=True,
        shift_id="shift-2",
    )
    # Existing harvest_wave fields remain intact
    assert snap["schema_version"] == "1.0"
    assert snap["snapshot_id"].startswith("snap-")
    assert snap["wave_id"] == "rev62"
    assert "deltas" in snap
    assert snap["deltas"]["cognitive_errors"] == 1
    assert "files" in snap
    assert "budget_db" in snap
    # Cross-shift friction attached
    assert "cross_shift_friction" in snap
    assert snap["cross_shift_friction"]["shift_id"] == "shift-2"
    assert snap["cross_shift_friction"]["active_scars_count"] >= 1


# ---------------------------------------------------------------------------
# 2. Scar-to-Gate & Blood/SmartScript Guard Compilation
# ---------------------------------------------------------------------------


def test_compile_rule_to_guard_descriptor_smartscript_and_blood() -> None:
    valid_rule = CompiledScarRule(
        rule_id="scar-rule-shell-true-01",
        language="python",
        kind="ast_predicate",
        pattern_or_ast_predicate="ast:call:subprocess.run:kwarg_true:shell",
        severity="P1",
        counterexample="import subprocess\nsubprocess.run(cmd, shell=True)",
        source_pr="shift:shift-2",
        reason="Prevent shell injection in hooks",
        expires_after_waves=5,
        wave_id="rev61",
        affected_globs=["hooks/**"],
        title="Forbid subprocess.run(..., shell=True)",
        created_wave_index=61,
    )

    ss_guard = compile_rule_to_guard_descriptor(valid_rule, guard_kind="smartscript")
    assert ss_guard["guard_kind"] == "smartscript"
    assert ss_guard["guard_id"].startswith("guard-ss-")
    assert ss_guard["active"] is True
    assert ss_guard["verification_receipt"]["verified"] is True
    assert ss_guard["verification_receipt"]["caught_counterexample"] is True
    assert ss_guard["verification_receipt"]["false_positive_count"] == 0
    assert "smartscript_step" in ss_guard
    assert ss_guard["expires_at_utc"]

    blood_guard = compile_rule_to_guard_descriptor(valid_rule, guard_kind="blood")
    assert blood_guard["guard_kind"] == "blood"
    assert blood_guard["guard_id"].startswith("guard-blood-")
    assert blood_guard["active"] is True
    assert blood_guard["verification_receipt"]["verified"] is True
    assert "blood_guard_expr" in blood_guard

    with pytest.raises(ValueError):
        compile_rule_to_guard_descriptor(valid_rule, guard_kind="unknown_kind")


def test_compile_rule_to_guard_descriptor_rejects_overly_broad_or_invalid_rule() -> None:
    overly_broad = CompiledScarRule(
        rule_id="scar-rule-broad-01",
        language="python",
        kind="regex",
        pattern_or_ast_predicate=".*",
        severity="P1",
        counterexample="import subprocess\nsubprocess.run(cmd, shell=True)",
        source_pr="shift:shift-2",
        reason="Overly broad regex should fail clean corpus check",
        expires_after_waves=5,
        wave_id="rev61",
        affected_globs=["hooks/**"],
        created_wave_index=61,
    )
    broad_guard = compile_rule_to_guard_descriptor(overly_broad, guard_kind="smartscript")
    assert broad_guard["active"] is False
    assert broad_guard["verification_receipt"]["verified"] is False

    missing_reason = CompiledScarRule(
        rule_id="scar-rule-noreason-01",
        language="python",
        kind="ast_predicate",
        pattern_or_ast_predicate="ast:call:subprocess.run:kwarg_true:shell",
        severity="P1",
        counterexample="import subprocess\nsubprocess.run(cmd, shell=True)",
        source_pr="shift:shift-2",
        reason="",
        expires_after_waves=5,
        wave_id="rev61",
        affected_globs=["hooks/**"],
        created_wave_index=61,
    )
    noreason_guard = compile_rule_to_guard_descriptor(missing_reason, guard_kind="blood")
    assert noreason_guard["active"] is False
    assert noreason_guard["verification_receipt"]["verified"] is False


def test_distill_cross_shift_scars_end_to_end(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    _append_jsonl(
        ops_dir / "cognitive_traces.jsonl",
        [
            {
                "ts_utc": "2026-12-01T10:00:00Z",
                "level": "error",
                "title": "Unsafe subprocess shell=True in hooks/bad.py",
                "symptom": "subprocess.run(cmd, shell=True) used in hooks/bad.py",
                "counterexample": "import subprocess\nsubprocess.run(cmd, shell=True)",
                "affected_paths": ["hooks/bad.py"],
                "severity": "P1",
            },
            {
                "ts_utc": "2026-12-02T10:00:00Z",
                "level": "error",
                "title": "Unsafe subprocess shell=True in hooks/bad.py",
                "symptom": "subprocess.run(cmd, shell=True) used in hooks/bad.py",
                "counterexample": "import subprocess\nsubprocess.run(cmd, shell=True)",
                "affected_paths": ["hooks/bad.py"],
                "severity": "P1",
            },
        ],
    )

    result = distill_cross_shift_scars(
        tmp_path,
        shift_id="shift-2",
        wave_id="rev61",
        current_wave_index=61,
        min_occurrences=2,
        guard_kind="smartscript",
    )
    assert result["schema_version"] == "1.0"
    assert result["shift_id"] == "shift-2"
    assert result["wave_id"] == "rev61"
    assert result["active_rules_count"] >= 1
    assert result["active_guards_count"] >= 1
    assert (tmp_path / COMPILED_RULES_RELPATH).is_file()
    assert (tmp_path / COMPILED_GUARDS_RELPATH).is_file()

    guards_data = json.loads((tmp_path / COMPILED_GUARDS_RELPATH).read_text(encoding="utf-8"))
    guards_list = guards_data.get("guards", guards_data) if isinstance(guards_data, dict) else guards_data
    assert any(g.get("active") is True and g.get("verification_receipt", {}).get("verified") is True for g in guards_list)


# ---------------------------------------------------------------------------
# 3. Strict Reason+Expiry Pruning
# ---------------------------------------------------------------------------


def test_prune_expired_harvested_scars_all_conditions(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    store_path = ops_dir / CROSS_SHIFT_SCARS_REL
    store_path.parent.mkdir(parents=True, exist_ok=True)

    now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
    past_iso = (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    future_iso = (now + timedelta(days=15)).strftime("%Y-%m-%dT%H:%M:%SZ")

    scars = [
        {
            "scar_id": "xshift-wave-expired",
            "reason": "Old wave scar",
            "created_wave_index": 50,
            "expires_after_waves": 5,
            "expires_at_utc": future_iso,
            "superseded_by": None,
            "status": "active",
        },
        {
            "scar_id": "xshift-ttl-expired",
            "reason": "TTL expired scar",
            "created_wave_index": 59,
            "expires_after_waves": 5,
            "expires_at_utc": past_iso,
            "superseded_by": None,
            "status": "active",
        },
        {
            "scar_id": "xshift-missing-reason",
            "reason": "",
            "created_wave_index": 59,
            "expires_after_waves": 5,
            "expires_at_utc": future_iso,
            "superseded_by": None,
            "status": "active",
        },
        {
            "scar_id": "xshift-superseded",
            "reason": "Superseded by newer scar",
            "created_wave_index": 59,
            "expires_after_waves": 5,
            "expires_at_utc": future_iso,
            "superseded_by": None,
            "status": "active",
        },
        {
            "scar_id": "xshift-still-valid",
            "reason": "Still active and valid",
            "created_wave_index": 59,
            "expires_after_waves": 5,
            "expires_at_utc": future_iso,
            "superseded_by": None,
            "status": "active",
        },
    ]
    store_path.write_text(json.dumps({"schema_version": "1.0", "scars": scars}), encoding="utf-8")

    receipt = prune_expired_harvested_scars(
        ops_dir,
        current_wave_index=60,
        now_utc=now,
        superseded_map={"xshift-superseded": "xshift-still-valid"},
    )
    assert receipt["before_count"] == 5
    assert receipt["after_count"] == 1
    assert receipt["pruned_count"] == 4
    assert set(receipt["pruned_ids"]) == {
        "xshift-wave-expired",
        "xshift-ttl-expired",
        "xshift-missing-reason",
        "xshift-superseded",
    }
    assert receipt["pruned_at_utc"]


def test_prune_compiled_scars_and_guards_writes_auditable_receipt(tmp_path: Path) -> None:
    now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
    past_iso = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    future_iso = (now + timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ")

    rules_path = tmp_path / COMPILED_RULES_RELPATH
    guards_path = tmp_path / COMPILED_GUARDS_RELPATH
    rules_path.parent.mkdir(parents=True, exist_ok=True)

    rules_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "rules": [
                    {
                        "rule_id": "rule-wave-expired",
                        "language": "python",
                        "kind": "ast_predicate",
                        "pattern_or_ast_predicate": "ast:bare_except",
                        "severity": "P1",
                        "counterexample": "except: pass",
                        "source_pr": "#1",
                        "reason": "Expired by wave",
                        "expires_after_waves": 3,
                        "created_wave_index": 50,
                    },
                    {
                        "rule_id": "rule-missing-reason",
                        "language": "python",
                        "kind": "ast_predicate",
                        "pattern_or_ast_predicate": "ast:bare_except",
                        "severity": "P1",
                        "counterexample": "except: pass",
                        "source_pr": "#2",
                        "reason": "",
                        "expires_after_waves": 5,
                        "created_wave_index": 59,
                    },
                    {
                        "rule_id": "rule-superseded",
                        "language": "python",
                        "kind": "ast_predicate",
                        "pattern_or_ast_predicate": "ast:bare_except",
                        "severity": "P1",
                        "counterexample": "except: pass",
                        "source_pr": "#3",
                        "reason": "Replaced by v2",
                        "expires_after_waves": 5,
                        "created_wave_index": 59,
                    },
                    {
                        "rule_id": "rule-keep",
                        "language": "python",
                        "kind": "ast_predicate",
                        "pattern_or_ast_predicate": "ast:bare_except",
                        "severity": "P1",
                        "counterexample": "except: pass",
                        "source_pr": "#4",
                        "reason": "Active rule",
                        "expires_after_waves": 5,
                        "created_wave_index": 59,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    guards_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "guards": [
                    {
                        "guard_id": "guard-ttl-expired",
                        "rule_id": "rule-keep",
                        "reason": "TTL expired",
                        "expires_after_waves": 5,
                        "created_wave_index": 59,
                        "expires_at_utc": past_iso,
                        "active": True,
                    },
                    {
                        "guard_id": "guard-keep",
                        "rule_id": "rule-keep",
                        "reason": "Still valid",
                        "expires_after_waves": 5,
                        "created_wave_index": 59,
                        "expires_at_utc": future_iso,
                        "active": True,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    receipt = prune_compiled_scars_and_guards(
        tmp_path,
        current_wave_index=60,
        now_utc=now,
        superseded_rules={"rule-superseded": "rule-keep"},
    )
    assert receipt["before_counts"]["rules"] == 4
    assert receipt["after_counts"]["rules"] == 1
    assert receipt["before_counts"]["guards"] == 2
    assert receipt["after_counts"]["guards"] == 1
    assert "rule-wave-expired" in receipt["pruned_ids"]
    assert "rule-missing-reason" in receipt["pruned_ids"]
    assert "rule-superseded" in receipt["pruned_ids"]
    assert "guard-ttl-expired" in receipt["pruned_ids"]
    assert receipt["superseded_by"] == {"rule-superseded": "rule-keep"}
    assert receipt["pruned_at_utc"]

    receipts_jsonl = tmp_path / PRUNING_RECEIPTS_RELPATH
    assert receipts_jsonl.is_file()
    lines = [json.loads(line) for line in receipts_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) >= 1
    assert lines[-1]["pruned_at_utc"] == receipt["pruned_at_utc"]


# ---------------------------------------------------------------------------
# 4. Real Live Entrypoint Test (runtime evaluation + CLI dispatch)
# ---------------------------------------------------------------------------


def test_live_distilled_rule_evaluation_and_cli_entrypoint(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    _append_jsonl(
        ops_dir / "cognitive_traces.jsonl",
        [
            {
                "ts_utc": "2026-12-05T08:00:00Z",
                "level": "error",
                "title": "Forbid subprocess.run shell=True in hooks/bad.py",
                "symptom": "subprocess.run(cmd, shell=True) in hooks/bad.py",
                "counterexample": "import subprocess\nsubprocess.run(cmd, shell=True)",
                "affected_paths": ["hooks/*.py"],
                "severity": "P1",
            }
        ],
    )

    distill_cross_shift_scars(
        tmp_path,
        shift_id="shift-live",
        wave_id="rev62",
        current_wave_index=62,
        min_occurrences=1,
    )

    bad_file = tmp_path / "hooks" / "bad.py"
    bad_file.parent.mkdir(parents=True, exist_ok=True)
    bad_file.write_text("import subprocess\nsubprocess.run(['echo', 'hi'], shell=True)\n", encoding="utf-8")

    good_file = tmp_path / "hooks" / "good.py"
    good_file.write_text("import subprocess\nsubprocess.run(['echo', 'hi'], shell=False)\n", encoding="utf-8")

    bad_eval = evaluate_compiled_scar_rules(
        ["hooks/bad.py"],
        repo_root=tmp_path,
        current_wave_index=62,
    )
    assert bad_eval["passed"] is False
    assert len(bad_eval["violations"]) >= 1

    good_eval = evaluate_compiled_scar_rules(
        ["hooks/good.py"],
        repo_root=tmp_path,
        current_wave_index=62,
    )
    assert good_eval["passed"] is True
    assert good_eval["violations"] == []

    # Real CLI entrypoint dispatch
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.cli", "rsi", "--help"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0
    assert "rsi" in proc.stdout.lower() or "usage" in proc.stdout.lower()
