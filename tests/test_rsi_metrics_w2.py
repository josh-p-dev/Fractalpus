"""Unit tests for Slice A: rsi_metrics.py sibling pcp_card.json backfill."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path


def _load_rsi_metrics():
    repo_root = Path(__file__).resolve().parent.parent
    module_path = repo_root / "scripts" / "rsi_metrics.py"
    spec = importlib.util.spec_from_file_location("rsi_metrics_w2", module_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rsi_metrics = _load_rsi_metrics()


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _missing_cid_warnings(discovery: dict) -> list[str]:
    return [w for w in discovery.get("warnings", []) if w.startswith("missing_conversation_id:")]


def test_done_backfills_from_sibling_pcp_card(tmp_path: Path) -> None:
    shift_dir = tmp_path / "waves" / "w2" / "slot_a"
    _write_json(shift_dir / "pcp_card.json", {
        "conversation_id": "conv-done-123",
        "pcp_level": "L3",
        "role": "author",
    })
    _write_json(shift_dir / "DONE.json", {
        "slot": "slot_a",
        "status": "completed",
    })

    records, discovery = rsi_metrics.scan_ops_dir(tmp_path)

    assert _missing_cid_warnings(discovery) == []
    assert "conv-done-123" in records
    rec = records["conv-done-123"]
    assert rec["has_done"] is True
    assert rec.get("conversation_id_source") == "pcp_card_backfill"


def test_done_empty_or_null_cid_backfills_from_sibling_pcp_card(tmp_path: Path) -> None:
    dir_empty = tmp_path / "waves" / "w2" / "slot_empty"
    _write_json(dir_empty / "pcp_card.json", {
        "conversation_id": "conv-empty-456",
        "pcp_level": "L3",
    })
    _write_json(dir_empty / "DONE.json", {
        "conversation_id": "   ",
        "slot": "slot_empty",
        "status": "completed",
    })

    dir_null = tmp_path / "waves" / "w2" / "slot_null"
    _write_json(dir_null / "pcp_card.json", {
        "conversation_id": "conv-null-789",
        "pcp_level": "L3",
    })
    _write_json(dir_null / "DONE.json", {
        "conversation_id": None,
        "slot": "slot_null",
        "status": "completed",
    })

    records, discovery = rsi_metrics.scan_ops_dir(tmp_path)

    assert _missing_cid_warnings(discovery) == []
    assert records["conv-empty-456"]["has_done"] is True
    assert records["conv-empty-456"].get("conversation_id_source") == "pcp_card_backfill"
    assert records["conv-null-789"]["has_done"] is True
    assert records["conv-null-789"].get("conversation_id_source") == "pcp_card_backfill"


def test_shift_handoff_backfills_from_sibling_pcp_card(tmp_path: Path) -> None:
    shift_dir = tmp_path / "waves" / "w2" / "shift_1"
    _write_json(shift_dir / "pcp_card.json", {
        "conversation_id": "conv-hoff-321",
        "pcp_level": "L2",
    })
    _write_json(shift_dir / "SHIFT_HANDOFF.json", {
        "shift_id": "shift_1",
        "role_level": "L2",
        "trigger_level": "soft",
    })

    records, discovery = rsi_metrics.scan_ops_dir(tmp_path)

    assert _missing_cid_warnings(discovery) == []
    assert "conv-hoff-321" in records
    rec = records["conv-hoff-321"]
    assert rec["has_handoff"] is True
    assert rec.get("conversation_id_source") == "pcp_card_backfill"


def test_backfill_follows_sibling_pcp_card_ref(tmp_path: Path) -> None:
    flat_card = tmp_path / "shifts" / "flat-ref-card.json"
    _write_json(flat_card, {
        "conversation_id": "conv-ref-999",
        "pcp_level": "L3",
    })
    shift_dir = tmp_path / "waves" / "w2" / "slot_ref"
    _write_json(shift_dir / "pcp_card.json", {
        "$ref": "shifts/flat-ref-card.json",
    })
    _write_json(shift_dir / "DONE.json", {
        "slot": "slot_ref",
        "status": "completed",
    })

    records, discovery = rsi_metrics.scan_ops_dir(tmp_path)

    assert _missing_cid_warnings(discovery) == []
    assert "conv-ref-999" in records
    assert records["conv-ref-999"]["has_done"] is True
    assert records["conv-ref-999"].get("conversation_id_source") == "pcp_card_backfill"


def test_warning_emitted_when_neither_artifact_nor_pcp_card_has_cid(tmp_path: Path) -> None:
    done_dir = tmp_path / "waves" / "w2" / "slot_missing_done"
    _write_json(done_dir / "pcp_card.json", {
        "pcp_level": "L3",
    })
    _write_json(done_dir / "DONE.json", {
        "slot": "slot_missing_done",
        "status": "completed",
    })

    hoff_dir = tmp_path / "waves" / "w2" / "slot_missing_hoff"
    _write_json(hoff_dir / "SHIFT_HANDOFF.json", {
        "shift_id": "slot_missing_hoff",
        "role_level": "L2",
    })

    _records, discovery = rsi_metrics.scan_ops_dir(tmp_path)
    missing = _missing_cid_warnings(discovery)
    assert len(missing) == 2
    assert any("slot_missing_done" in w for w in missing)
    assert any("slot_missing_hoff" in w for w in missing)
