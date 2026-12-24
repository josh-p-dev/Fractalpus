"""Tests for scripts/race_to_router_ingest.py."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scripts import dispatch_topology_router as dtr
from scripts import race_to_router_ingest as rtri


def _make_race_dir(root: Path, name: str = "live_race_test") -> Path:
    race_dir = root / name
    traces = {
        "flat_dag_successor": {
            "topology": "flat_dag_successor",
            "elapsed_seconds": 103.6,
            "tests_exit_code": 0,
        },
        "fractalpus_4tier": {
            "topology": "fractalpus_4tier",
            "elapsed_seconds": 152.39,
            "tests_exit_code": 1,
        },
        "heterarchy": {
            "topology": "heterarchy",
            "elapsed_seconds": 222.268,
            "tests_exit_code": 0,
        },
    }
    for topo, payload in traces.items():
        subdir = race_dir / topo
        subdir.mkdir(parents=True, exist_ok=True)
        (subdir / "trace.json").write_text(json.dumps(payload), encoding="utf-8")
    return race_dir


def test_clean_ingest_matches_evaluate_ledger(tmp_path: Path) -> None:
    race_dir = _make_race_dir(tmp_path)
    ledger = tmp_path / "ledger.jsonl"

    exit_code = rtri.main(
        [
            "--race-dir",
            str(race_dir),
            "--ledger",
            str(ledger),
            "--features",
            json.dumps({"files": 2, "shared_contracts": 0, "risk": "low"}),
            "--notes",
            "synthetic clean ingest",
            "--json",
        ]
    )
    assert exit_code == 0
    assert ledger.is_file()

    report = dtr.evaluate_ledger(ledger)
    assert report["total_races"] == 1
    assert report["per_topology_wins"]["flat_dag_successor"] == 1
    assert report["records_evaluated"][0]["oracle_winner"] == "flat_dag_successor"


def test_dry_run_does_not_create_or_modify_ledger(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    race_dir = _make_race_dir(tmp_path)
    ledger = tmp_path / "nonexistent_ledger.jsonl"

    exit_code = rtri.main(
        [
            "--race-dir",
            str(race_dir),
            "--ledger",
            str(ledger),
            "--dry-run",
            "--json",
        ]
    )
    assert exit_code == 0
    assert not ledger.exists()

    payload = json.loads(capsys.readouterr().out)
    assert payload["task_id"] == "live_race_test"
    assert payload["winner"] == "flat_dag_successor"
    assert set(payload["outcomes"].keys()) == set(dtr.TOPOLOGIES)
    assert payload["outcomes"]["fractalpus_4tier"]["passed"] is False
    assert set(payload["features"].keys()) == set(dtr.ALLOWED_FEATURE_FIELDS)


def test_duplicate_task_id_rejected_and_overwritten(tmp_path: Path) -> None:
    race_dir = _make_race_dir(tmp_path)
    ledger = tmp_path / "ledger.jsonl"

    assert rtri.main(["--race-dir", str(race_dir), "--ledger", str(ledger)]) == 0
    # Second attempt without --allow-overwrite must fail closed.
    assert rtri.main(["--race-dir", str(race_dir), "--ledger", str(ledger)]) == 2
    assert len(dtr.load_ledger(ledger)) == 1

    # With --allow-overwrite it replaces the existing record cleanly.
    assert (
        rtri.main(
            [
                "--race-dir",
                str(race_dir),
                "--ledger",
                str(ledger),
                "--notes",
                "replaced",
                "--allow-overwrite",
            ]
        )
        == 0
    )
    records = dtr.load_ledger(ledger)
    assert len(records) == 1
    assert records[0]["notes"] == "replaced"


@pytest.mark.parametrize("leaked_field", ["elapsed_seconds", "winner"])
def test_zero_leakage_validation_rejects_forbidden_features(
    tmp_path: Path, leaked_field: str
) -> None:
    race_dir = _make_race_dir(tmp_path)
    ledger = tmp_path / "ledger.jsonl"

    bad_features = {"files": 1, leaked_field: 123}
    exit_code = rtri.main(
        [
            "--race-dir",
            str(race_dir),
            "--ledger",
            str(ledger),
            "--features",
            json.dumps(bad_features),
        ]
    )
    assert exit_code == 2
    assert not ledger.exists()


def test_missing_trace_fails_closed(tmp_path: Path) -> None:
    empty_dir = tmp_path / "empty_race"
    empty_dir.mkdir()
    ledger = tmp_path / "ledger.jsonl"

    assert rtri.main(["--race-dir", str(empty_dir), "--ledger", str(ledger)]) == 2
    assert not ledger.exists()

    missing_dir = tmp_path / "does_not_exist"
    assert rtri.main(["--race-dir", str(missing_dir), "--ledger", str(ledger)]) == 2
    assert not ledger.exists()


@pytest.mark.parametrize(
    "bad_mode", ["simulated", "incomplete", "failed", "unknown", "", None]
)
def test_non_live_evidence_mode_in_trace_fails_closed(
    tmp_path: Path, bad_mode: object
) -> None:
    race_dir = _make_race_dir(tmp_path)
    trace_path = race_dir / "flat_dag_successor" / "trace.json"
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    trace["evidence_mode"] = bad_mode
    trace_path.write_text(json.dumps(trace), encoding="utf-8")

    ledger = tmp_path / "ledger.jsonl"
    assert rtri.main(["--race-dir", str(race_dir), "--ledger", str(ledger)]) == 2
    assert not ledger.exists()


@pytest.mark.parametrize("meta_name", ["race_report.json", "race_meta.json"])
@pytest.mark.parametrize(
    "bad_mode", ["simulated", "incomplete", "failed", "unknown", "", None]
)
def test_non_live_evidence_mode_in_meta_fails_closed(
    tmp_path: Path, meta_name: str, bad_mode: object
) -> None:
    race_dir = _make_race_dir(tmp_path)
    (race_dir / meta_name).write_text(
        json.dumps({"evidence_mode": bad_mode}), encoding="utf-8"
    )

    ledger = tmp_path / "ledger.jsonl"
    assert rtri.main(["--race-dir", str(race_dir), "--ledger", str(ledger)]) == 2
    assert not ledger.exists()


def test_live_evidence_mode_succeeds_and_overwrites_atomically(
    tmp_path: Path,
) -> None:
    race_dir = _make_race_dir(tmp_path)
    (race_dir / "race_report.json").write_text(
        json.dumps({"evidence_mode": "live"}), encoding="utf-8"
    )
    (race_dir / "race_meta.json").write_text(
        json.dumps({"evidence_mode": "live"}), encoding="utf-8"
    )
    trace_path = race_dir / "flat_dag_successor" / "trace.json"
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    trace["evidence_mode"] = "live"
    trace_path.write_text(json.dumps(trace), encoding="utf-8")

    ledger = tmp_path / "ledger.jsonl"
    assert rtri.main(["--race-dir", str(race_dir), "--ledger", str(ledger)]) == 0
    assert (
        rtri.main(
            [
                "--race-dir",
                str(race_dir),
                "--ledger",
                str(ledger),
                "--notes",
                "live overwrite",
                "--allow-overwrite",
            ]
        )
        == 0
    )
    records = dtr.load_ledger(ledger)
    assert len(records) == 1
    assert records[0]["notes"] == "live overwrite"


def test_rewrite_ledger_replacing_uses_locked_rewrite_jsonl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = tmp_path / "ledger.jsonl"
    called: list[tuple[Path, list[dict[str, object]]]] = []

    def fake_locked_rewrite(path: Path, records: object) -> None:
        called.append((path, list(records)))  # type: ignore[arg-type]

    monkeypatch.setattr(rtri.storage_io, "locked_rewrite_jsonl", fake_locked_rewrite)

    entry = {"task_id": "t1", "winner": "flat_dag_successor"}
    rtri._rewrite_ledger_replacing(ledger, "t1", entry)

    assert len(called) == 1
    assert called[0][0] == ledger
    assert called[0][1] == [entry]
    assert not ledger.exists()
