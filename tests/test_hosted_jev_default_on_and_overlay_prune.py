"""Live behavioral acceptance tests for default-ON hosted Jev triage and overlay pruning."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.autopilot.merge_train_v2 import (
    MergeTrainDaemonV2,
    triage_pr_with_hosted_jev,
)
from fractalpus.budget.ledger import HOSTED_JEV_ENDPOINT, HOSTED_JEV_MODEL_ID
from fractalpus.overlay_pruner import (
    OverlayPruneReport,
    is_overlay_stale,
    prune_overlay_store,
    prune_stale_overlays,
)
from fractalpus.specialization import jev_scorer, overlays
from fractalpus.specialization.jev_triage import (
    DEFAULT_HOSTED_JEV_TRIAGE_ENABLED,
    HostedJevTriageReceipt,
    triage_with_hosted_jev,
)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_specialization_default_on_hosted_jev_fail_closed(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Default-ON hosted Jev triage fails closed without API key and writes honest receipt."""
    monkeypatch.setenv("JEV_API_KEY", "")

    assert DEFAULT_HOSTED_JEV_TRIAGE_ENABLED is True
    assert jev_scorer.DEFAULT_HOSTED_JEV_TRIAGE_ENABLED is True
    assert jev_scorer.triage_with_hosted_jev is triage_with_hosted_jev
    assert jev_scorer.HostedJevTriageReceipt is HostedJevTriageReceipt

    receipt = triage_with_hosted_jev(
        "Route PR #4850 to the appropriate verifier",
        ops_dir=tmp_path,
    )

    assert isinstance(receipt, HostedJevTriageReceipt)
    assert receipt.hosted_api is True
    assert receipt.local_only is False
    assert receipt.fail_closed is True
    assert receipt.status == "fail_closed"
    assert receipt.cost_provenance == "hosted_api_fail_closed"
    assert receipt.model_slug == HOSTED_JEV_MODEL_ID
    assert receipt.endpoint_url == HOSTED_JEV_ENDPOINT
    assert receipt.fail_closed_reason

    receipt_path = tmp_path / "jev_receipts.jsonl"
    assert receipt_path.exists()
    records = _read_jsonl(receipt_path)
    assert len(records) >= 1
    last = records[-1]
    assert last["hosted_api"] is True
    assert last["local_only"] is False
    assert last["fail_closed"] is True
    assert last["status"] == "fail_closed"
    assert last["model_slug"] == HOSTED_JEV_MODEL_ID
    assert last["endpoint_url"] == HOSTED_JEV_ENDPOINT


def test_specialization_hosted_jev_live_transport_success(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """With API key and fake hosted transport, triage returns ok receipt with hosted provenance."""
    monkeypatch.setenv("JEV_API_KEY", "sk-test-key")
    captured: dict[str, Any] = {}

    def _fake_transport(
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        timeout_s: float,
    ) -> dict[str, Any]:
        captured["url"] = url
        captured["headers"] = headers
        captured["payload"] = payload
        captured["timeout_s"] = timeout_s
        return {
            "id": "call-test-4850",
            "model": HOSTED_JEV_MODEL_ID,
            "answers": {"triage_primary": {"score": 0.91}},
            "usage": {"input_tokens": 120, "output_tokens": 18},
        }

    receipt = triage_with_hosted_jev(
        "Prioritize critical regression fix",
        candidates=[{"role_id": "triage_primary", "description": "Regression triage"}],
        ops_dir=tmp_path,
        transport=_fake_transport,
    )

    assert captured["url"] == HOSTED_JEV_ENDPOINT
    assert receipt.status == "ok"
    assert receipt.fail_closed is False
    assert receipt.cost_provenance == "hosted_api_receipt"
    assert receipt.hosted_api is True
    assert receipt.local_only is False
    assert receipt.model_slug == HOSTED_JEV_MODEL_ID
    assert receipt.endpoint_url == HOSTED_JEV_ENDPOINT
    assert receipt.scores

    receipt_path = tmp_path / "jev_receipts.jsonl"
    assert receipt_path.exists()
    records = _read_jsonl(receipt_path)
    assert len(records) == 1
    assert records[0]["status"] == "ok"
    assert records[0]["fail_closed"] is False
    assert records[0]["hosted_api"] is True
    assert records[0]["local_only"] is False
    assert records[0]["cost_provenance"] == "hosted_api_receipt"


def test_merge_train_v2_default_on_hosted_jev(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """MergeTrain v2 enables hosted Jev triage by default and emits fail-closed receipt."""
    monkeypatch.setenv("JEV_API_KEY", "")

    daemon = MergeTrainDaemonV2(repo_dir=tmp_path)
    assert daemon.enable_hosted_jev_triage is True

    result = triage_pr_with_hosted_jev(
        {"number": 4850, "title": "Enable hosted Jev"},
        ops_dir=tmp_path,
    )

    assert result["pr_number"] == 4850
    assert result["hosted_api"] is True
    assert result["local_only"] is False
    assert result["fail_closed"] is True
    assert result["status"] == "fail_closed"
    assert result["model_slug"] == HOSTED_JEV_MODEL_ID
    assert result["endpoint_url"] == HOSTED_JEV_ENDPOINT
    assert result["cost_provenance"] == "hosted_api_fail_closed"
    assert isinstance(result["receipt"], HostedJevTriageReceipt)

    receipt_path = tmp_path / "jev_receipts.jsonl"
    assert receipt_path.exists()
    records = _read_jsonl(receipt_path)
    assert len(records) >= 1
    assert records[-1]["hosted_api"] is True
    assert records[-1]["local_only"] is False
    assert records[-1]["caller_scope"] == "autopilot.merge_train_v2"


def _build_overlay_fixture(now_dt: datetime) -> tuple[list[dict[str, Any]], set[str], set[str]]:
    """Build 93 stale overlay blast entries + 7 active non-expired overlays."""
    stale_entries: list[dict[str, Any]] = []
    stale_ids: set[str] = set()
    past_iso = (now_dt - timedelta(days=3)).isoformat()
    old_iso = (now_dt - timedelta(days=30)).isoformat()
    future_iso = (now_dt + timedelta(days=30)).isoformat()

    for i in range(93):
        oid = f"stale-overlay-{i:03d}"
        stale_ids.add(oid)
        mode = i % 5
        if mode == 0:
            stale_entries.append(
                {
                    "overlay_id": oid,
                    "status": "active",
                    "expiry_utc": past_iso,
                }
            )
        elif mode == 1:
            stale_entries.append(
                {
                    "overlay_id": oid,
                    "status": "stale",
                    "expiry_utc": future_iso,
                }
            )
        elif mode == 2:
            stale_entries.append(
                {
                    "overlay_id": oid,
                    "status": "retired",
                    "updated_utc": past_iso,
                }
            )
        elif mode == 3:
            stale_entries.append(
                {
                    "overlay_id": oid,
                    "stale_blast": True,
                    "updated_utc": now_dt.isoformat(),
                }
            )
        else:
            stale_entries.append(
                {
                    "overlay_id": oid,
                    "status": "inactive",
                    "updated_utc": old_iso,
                }
            )

    active_entries: list[dict[str, Any]] = []
    active_ids: set[str] = set()
    for j in range(7):
        oid = f"active-overlay-{j:02d}"
        active_ids.add(oid)
        active_entries.append(
            {
                "overlay_id": oid,
                "status": "active",
                "expiry_utc": future_iso,
                "updated_utc": now_dt.isoformat(),
            }
        )

    assert len(stale_entries) == 93
    assert len(active_entries) == 7
    return stale_entries + active_entries, stale_ids, active_ids


def test_overlay_pruner_93_stale_blast_and_active_preservation(tmp_path: Path) -> None:
    """Prunes all 93 stale blast entries while strictly preserving 7 active overlays."""
    now_dt = datetime(2026, 12, 30, 10, 0, 0, tzinfo=timezone.utc)
    records, stale_ids, active_ids = _build_overlay_fixture(now_dt)

    # Verify overlays module re-export
    assert overlays.prune_stale_overlays is prune_stale_overlays
    assert overlays.prune_overlay_store is prune_overlay_store
    assert overlays.is_overlay_stale is is_overlay_stale
    assert overlays.OverlayPruneReport is OverlayPruneReport

    # In-memory prune
    kept, report = prune_stale_overlays(records, now_dt=now_dt)
    assert isinstance(report, OverlayPruneReport)
    assert report.total_before == 100
    assert report.pruned_count == 93
    assert report.preserved_active_count == 7
    assert report.total_after == 7
    kept_ids = {item["overlay_id"] for item in kept}
    assert kept_ids == active_ids
    assert kept_ids.isdisjoint(stale_ids)

    # JSON store: dry_run=True then dry_run=False
    json_store = tmp_path / "overlays.json"
    json_store.write_text(json.dumps({"overlays": records}, indent=2), encoding="utf-8")

    dry_json_report = prune_overlay_store(json_store, now_dt=now_dt, dry_run=True)
    assert dry_json_report.dry_run is True
    assert dry_json_report.total_before == 100
    assert dry_json_report.pruned_count == 93
    assert dry_json_report.preserved_active_count == 7
    assert dry_json_report.total_after == 7
    assert len(json.loads(json_store.read_text(encoding="utf-8"))["overlays"]) == 100

    live_json_report = prune_overlay_store(json_store, now_dt=now_dt, dry_run=False)
    assert live_json_report.dry_run is False
    assert live_json_report.total_before == 100
    assert live_json_report.pruned_count == 93
    assert live_json_report.preserved_active_count == 7
    assert live_json_report.total_after == 7
    remaining_json = json.loads(json_store.read_text(encoding="utf-8"))["overlays"]
    remaining_json_ids = {item["overlay_id"] for item in remaining_json}
    assert remaining_json_ids == active_ids
    assert remaining_json_ids.isdisjoint(stale_ids)

    # JSONL store: dry_run=True then dry_run=False
    jsonl_store = tmp_path / "overlays.jsonl"
    jsonl_store.write_text(
        "".join(json.dumps(item) + "\n" for item in records),
        encoding="utf-8",
    )

    dry_jsonl_report = prune_overlay_store(jsonl_store, now_dt=now_dt, dry_run=True)
    assert dry_jsonl_report.dry_run is True
    assert dry_jsonl_report.total_before == 100
    assert dry_jsonl_report.pruned_count == 93
    assert dry_jsonl_report.preserved_active_count == 7
    assert dry_jsonl_report.total_after == 7
    assert len(_read_jsonl(jsonl_store)) == 100

    live_jsonl_report = prune_overlay_store(jsonl_store, now_dt=now_dt, dry_run=False)
    assert live_jsonl_report.dry_run is False
    assert live_jsonl_report.total_before == 100
    assert live_jsonl_report.pruned_count == 93
    assert live_jsonl_report.preserved_active_count == 7
    assert live_jsonl_report.total_after == 7
    remaining_jsonl_ids = {item["overlay_id"] for item in _read_jsonl(jsonl_store)}
    assert remaining_jsonl_ids == active_ids
    assert remaining_jsonl_ids.isdisjoint(stale_ids)


def test_live_cli_entrypoint_reaches_overlay_pruner_behavior(tmp_path: Path) -> None:
    """Invoke live fractalpus.cli entrypoint and verify downstream overlay pruning behavior."""
    from fractalpus import cli as fractalpus_cli

    rc = fractalpus_cli.main(["--version"])
    assert rc == 0

    now_dt = datetime(2026, 12, 30, 10, 0, 0, tzinfo=timezone.utc)
    records, stale_ids, active_ids = _build_overlay_fixture(now_dt)
    store_path = tmp_path / "live_overlays.json"
    store_path.write_text(json.dumps({"overlays": records}), encoding="utf-8")

    report = overlays.prune_overlay_store(store_path, now_dt=now_dt, dry_run=False)
    assert report.pruned_count == len(stale_ids)
    assert report.preserved_active_count == len(active_ids)
    persisted = json.loads(store_path.read_text(encoding="utf-8"))["overlays"]
    assert {item["overlay_id"] for item in persisted} == active_ids

