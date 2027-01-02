"""Regression & integration tests for SING-40D (#9998).

Covers:
1. Direct CLI execution of ``scripts/exorcise_smartscript_shelfware.py`` without
   ``PYTHONPATH`` (repo-root ``sys.path`` bootstrap).
2. Single-pass ``classify_inventory()`` distinguishing wired active packs,
   graduation candidates, dormant Bucket-B shelfware, and theater references.
3. Reversible ``--apply`` / ``--restore`` exorcism archive with SHA-256 tamper
   detection (fail-closed).
4. ``run_smartscript_crystallizer_tick()`` scanning and graduating genuine
   multi-step ``.ops/smartscripts/reflex_drafts/`` BEFORE the 2 MiB WAL
   transcript byte cap can short-circuit the tick (``newly_crystallized_count > 0``).
5. Fail-closed rejection of noisy 1-step, unsafe, and shadow-divergent drafts.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from fractalpus.autopilot.subsystems.smartscript_crystallizer import (
    DEFAULT_MAX_BYTES_PER_TICK,
    run_smartscript_crystallizer_tick,
)
from fractalpus.smartscripts.crystallizer_shadow_cell import (
    verify_and_persist_shadow_receipt,
    verify_shadow_receipt_integrity,
)
from fractalpus.vitals.shelfware_and_wiring_gate import (
    CLASSIFICATION_DORMANT_SHELFWARE,
    CLASSIFICATION_LIVE_WIRED,
    classify_inventory,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
EXORCISE_SCRIPT = REPO_ROOT / "scripts" / "exorcise_smartscript_shelfware.py"


def _write_json(path: Path, payload: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _build_synthetic_shelfware_repo(root: Path) -> None:
    # 1. Active wired SmartScript (called via literal inside a function call).
    _write_json(
        root / "smartscripts" / "active-check.smartscript.json",
        {"id": "active-check", "steps": [{"step_index": 0, "action": "git status"}]},
    )
    py_caller = root / "fractalpus" / "runner.py"
    py_caller.parent.mkdir(parents=True, exist_ok=True)
    py_caller.write_text(
        'def run_it(dispatcher):\n    return dispatcher("active-check")\n',
        encoding="utf-8",
    )

    # 2. Dormant shelfware SmartScript (only referenced in a static registry dict).
    _write_json(
        root / "smartscripts" / "stale-orphan.smartscript.json",
        {"id": "stale-orphan", "steps": [{"step_index": 0, "action": "echo old"}]},
    )
    reg_file = root / "fractalpus" / "static_reg.py"
    reg_file.write_text(
        'CATALOG = {"old": "stale-orphan"}\n',
        encoding="utf-8",
    )

    # 3. High-value graduation candidate (reflex draft).
    _write_json(
        root / ".ops" / "smartscripts" / "reflex_drafts" / "verify-and-lint.smartscript.json",
        {
            "portal_id": "verify-and-lint",
            "recurrence_count": 3,
            "steps": [
                {"step_kind": "shell_command", "action": "ruff check ."},
                {"step_kind": "shell_command", "action": "pytest -q"},
            ],
        },
    )

    # 4. Text-dispatched SmartScript referenced via `smartscript run` in skills/.
    _write_json(
        root / "smartscripts" / "skill-dispatched.smartscript.json",
        {"id": "skill-dispatched", "steps": [{"step_index": 0, "action": "echo hi"}]},
    )
    skill_md = root / "skills" / "demo" / "SKILL.md"
    skill_md.parent.mkdir(parents=True, exist_ok=True)
    skill_md.write_text(
        "Run `fractalpus smartscript run skill-dispatched`.\n",
        encoding="utf-8",
    )


def test_exorcise_script_runs_directly_without_pythonpath(tmp_path: Path) -> None:
    _build_synthetic_shelfware_repo(tmp_path)
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)

    proc = subprocess.run(
        [sys.executable, "-B", str(EXORCISE_SCRIPT), "--dry-run", "--repo-root", str(tmp_path)],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["schema_version"] == "mm3.exorcism_archive_manifest.v1"
    assert payload["mode"] == "dry_run"
    assert payload["applied"] is False

    wired_ids = {row["asset_id"] for row in payload["wired_active"]}
    grad_ids = {row["asset_id"] for row in payload["graduation_candidates"]}
    dormant_ids = {row["asset_id"] for row in payload["candidates"]}

    assert wired_ids == {"active-check", "skill-dispatched"}
    assert grad_ids == {"verify-and-lint"}
    assert dormant_ids == {"stale-orphan"}


def test_classify_inventory_distinguishes_theater_from_real_callers(tmp_path: Path) -> None:
    _build_synthetic_shelfware_repo(tmp_path)
    report = classify_inventory(tmp_path)
    by_id = {item.asset_id: item for item in report.assets}

    assert by_id["active-check"].classification == CLASSIFICATION_LIVE_WIRED
    assert by_id["skill-dispatched"].classification == CLASSIFICATION_LIVE_WIRED
    assert by_id["stale-orphan"].classification == CLASSIFICATION_DORMANT_SHELFWARE
    assert any(ref.startswith("static_registry:") for ref in by_id["stale-orphan"].theater_references)


def test_exorcise_apply_and_restore_roundtrip_and_tamper_fail_closed(tmp_path: Path) -> None:
    _build_synthetic_shelfware_repo(tmp_path)
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)

    orphan = tmp_path / "smartscripts" / "stale-orphan.smartscript.json"
    original_bytes = orphan.read_bytes()

    apply_proc = subprocess.run(
        [sys.executable, "-B", str(EXORCISE_SCRIPT), "--apply", "--repo-root", str(tmp_path)],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert apply_proc.returncode == 0, apply_proc.stderr
    assert not orphan.exists()
    archived = (
        tmp_path
        / ".ops"
        / "exorcism_archive"
        / "smartscripts"
        / "smartscripts"
        / "stale-orphan.smartscript.json"
    )
    assert archived.is_file()

    # Tamper with archived copy -> restore must fail closed.
    archived.write_bytes(original_bytes + b"\n# tampered\n")
    tamper_proc = subprocess.run(
        [sys.executable, "-B", str(EXORCISE_SCRIPT), "--restore", "--repo-root", str(tmp_path)],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert tamper_proc.returncode == 1
    assert not orphan.exists()

    # Restore exact bytes -> restore succeeds.
    archived.write_bytes(original_bytes)
    restore_proc = subprocess.run(
        [sys.executable, "-B", str(EXORCISE_SCRIPT), "--restore", "--repo-root", str(tmp_path)],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert restore_proc.returncode == 0, restore_proc.stderr
    assert orphan.read_bytes() == original_bytes


def test_crystallizer_graduates_multistep_reflex_drafts_before_2mb_wal_cap(
    tmp_path: Path,
) -> None:
    # Create > 2 MiB of WAL data so the transcript byte cap is guaranteed to trigger.
    wal_path = tmp_path / ".ops" / "trajectory_wal.jsonl"
    wal_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"event": "tool_call", "command": "echo " + ("x" * 900)}) + "\n"
    repeat_count = (DEFAULT_MAX_BYTES_PER_TICK // len(line.encode("utf-8"))) + 64
    wal_path.write_text(line * repeat_count, encoding="utf-8")
    assert wal_path.stat().st_size > DEFAULT_MAX_BYTES_PER_TICK

    drafts_dir = tmp_path / ".ops" / "smartscripts" / "reflex_drafts"
    drafts_dir.mkdir(parents=True, exist_ok=True)

    # Genuine multi-step safe recurring draft -> MUST graduate with SHA-256 shadow receipt.
    _write_json(
        drafts_dir / "lint-and-test.smartscript.json",
        {
            "portal_id": "lint-and-test",
            "workflow_name": "Lint and Test",
            "recurrence_count": 3,
            "steps": [
                {"step_kind": "shell_command", "action": "ruff check src"},
                {"step_kind": "shell_command", "action": "pytest -q tests"},
            ],
        },
    )
    # Noisy 1-step draft -> MUST be rejected.
    _write_json(
        drafts_dir / "reflex-gh-run-view-deadbe.smartscript.json",
        {
            "portal_id": "reflex-gh-run-view-deadbe",
            "recurrence_count": 5,
            "steps": [{"step_kind": "shell_command", "action": "gh run view 123"}],
        },
    )
    # Unsafe multi-step draft -> MUST fail closed.
    _write_json(
        drafts_dir / "unsafe-wipe.smartscript.json",
        {
            "portal_id": "unsafe-wipe",
            "recurrence_count": 4,
            "steps": [
                {"step_kind": "shell_command", "action": "echo start"},
                {"step_kind": "shell_command", "action": "rm -rf /"},
            ],
        },
    )

    result = run_smartscript_crystallizer_tick(tmp_path)

    # WAL cap (or time budget) genuinely triggered, yet reflex_drafts/ ran FIRST and graduated cleanly.
    assert result["budget_hit"] is True
    assert result["status"] == "budget_exhausted"
    assert 0 <= result["new_bytes_read"] <= DEFAULT_MAX_BYTES_PER_TICK
    assert result["reflex_drafts_scanned"] == 3
    assert result["newly_crystallized_count"] == 1
    assert result["newly_crystallized_names"] == ["lint-and-test"]

    graduated_ids = [item["skill_id"] for item in result["graduated_packs"]]
    assert graduated_ids == ["lint-and-test"]

    receipt_path = Path(result["graduated_packs"][0]["shadow_receipt_path"])
    assert receipt_path.is_file()
    assert verify_shadow_receipt_integrity(receipt_path) is True

    rejected_ids = {item["skill_id"] for item in result["reflex_drafts_rejected"]}
    assert rejected_ids == {"reflex-gh-run-view-deadbe", "unsafe-wipe"}
    assert not (tmp_path / ".ops" / "smartscripts" / "staged" / "unsafe-wipe").exists()
    assert not (tmp_path / ".ops" / "smartscripts" / "staged" / "reflex-gh-run-view-deadbe").exists()


def test_shadow_gate_fails_closed_on_divergent_digest(tmp_path: Path) -> None:
    receipts_dir = tmp_path / "shadow_receipts"
    decision = verify_and_persist_shadow_receipt(
        [
            {"step_kind": "shell_command", "action": "ruff check src"},
            {"step_kind": "shell_command", "action": "pytest -q tests"},
        ],
        motif_id="divergent-motif",
        receipts_dir=receipts_dir,
        expected_shadow_digest="0" * 64,
    )
    assert decision.passed is False
    assert decision.activated is False
    assert decision.receipt_path is None
    assert not (receipts_dir / "divergent-motif.shadow_receipt.json").exists()
