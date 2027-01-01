"""Tests for EJ-2 #8775: Py3.10 UTC import hygiene and overlay_id / exec_receipts propagation."""

from __future__ import annotations

import json
import pathlib
import re
from types import SimpleNamespace

from fractalpus.bus.launch import _propagate_result_overlay_id
from fractalpus.bus.retire import (
    _record_closed_loop_retire_outcomes,
    _run_retire_smartscript_and_s2_hooks,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_no_py311_datetime_utc_imports_in_fractalpus() -> None:
    pattern = re.compile(r"^\s*from\s+datetime\s+import\s+.*\bUTC\b", re.MULTILINE)
    offenders: list[str] = []
    for py_file in (REPO_ROOT / "fractalpus").rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        if pattern.search(text):
            offenders.append(str(py_file.relative_to(REPO_ROOT)))
    assert offenders == [], f"Found Py3.11-only datetime.UTC imports: {offenders}"


def test_propagate_result_overlay_id_backfills_selection_receipt_and_pcp_card() -> None:
    result = {
        "pre_dispatch_binding": {"overlay_id": "ovl-ej2-test"},
        "pcp_card": {"role": "builder", "level": "l3"},
        "dispatch_policy": {"selection_receipt": {"overlay_id": ""}},
    }
    args = SimpleNamespace(role="builder", level="l3")

    updated = _propagate_result_overlay_id(result, args)

    assert updated["overlay_id"] == "ovl-ej2-test"
    assert updated["pcp_card"]["overlay_id"] == "ovl-ej2-test"
    assert updated["dispatch_policy"]["selection_receipt"]["overlay_id"] == "ovl-ej2-test"


def test_record_closed_loop_retire_outcomes_writes_overlay_id_from_fallback_chain(
    tmp_path: pathlib.Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)

    # Fallback via pre_dispatch_binding
    _record_closed_loop_retire_outcomes(
        target_ops=ops_dir,
        repo_root=tmp_path,
        retired_cids=["cid-1"],
        context={
            "retired_card": {
                "role": "builder",
                "level": "l3",
                "model": "test-model",
                "pre_dispatch_binding": {"overlay_id": "ovl-from-binding"},
            },
            "passed": True,
        },
    )

    # Fallback via dispatch_policy.selection_receipt
    _record_closed_loop_retire_outcomes(
        target_ops=ops_dir,
        repo_root=tmp_path,
        retired_cids=["cid-2"],
        context={
            "retired_card": {
                "role": "builder",
                "level": "l3",
                "model": "test-model",
                "dispatch_policy": {"selection_receipt": {"overlay_id": "ovl-from-dp-receipt"}},
            },
            "passed": True,
        },
    )

    ledger_path = ops_dir / "routing_ledger.jsonl"
    assert ledger_path.is_file()
    rows = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 2
    assert rows[0]["overlay_id"] == "ovl-from-binding"
    assert rows[1]["overlay_id"] == "ovl-from-dp-receipt"


def test_retire_smartscript_hook_stamps_verified_and_effective_on_live_success(
    tmp_path: pathlib.Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    summary = _run_retire_smartscript_and_s2_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        retired_cids=["cid-live-1"],
        dry_run=False,
        failed=False,
    )
    assert summary["smartscript_receipt_recorded"] is True
    receipt_path = ops_dir / "smartscripts" / "exec_receipts.jsonl"
    rows = [json.loads(line) for line in receipt_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1
    assert rows[0]["success"] is True
    assert rows[0]["verified"] is True
    assert rows[0]["effective"] is True
