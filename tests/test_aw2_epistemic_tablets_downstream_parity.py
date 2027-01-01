"""AW-2 (#8090): Downstream parity tests for epistemic arrival tablets.

Covers:
1. ``octopus_unified_tools`` canonical resolution to
   ``fractalpus.epistemic.arrival_tablets`` and honest ``NO_TABLETS_YET`` status.
2. ``semantic_correction.run_semantic_correction_pass`` JSONL-first tablet store
   resolution (BOM, blank/malformed lines, precedence, legacy fallbacks, none).
3. ``arrival_tablets.run_arrival_tablets`` & CLI returning ``NO_TABLETS_YET`` on
   empty downstream repos while staying fail-closed (``BLOCKED_P0``) on real errors.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.consolidation.semantic_correction import run_semantic_correction_pass
from fractalpus.epistemic import arrival_tablets
from fractalpus.mcp_server.octopus_unified_tools import register_octopus_unified_tools
from fractalpus.mcp_server.tools import call_tool


def _make_empty_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "empty_repo"
    repo.mkdir(parents=True, exist_ok=True)
    return repo


# ---------------------------------------------------------------------------
# 1. octopus_unified_tools canonical epistemic_tablets dispatch
# ---------------------------------------------------------------------------


def test_mcp_epistemic_tablets_status_resolves_canonical_organ(tmp_path: Path) -> None:
    empty_repo = _make_empty_repo(tmp_path)
    register_octopus_unified_tools()

    res = call_tool("epistemic_tablets", {"action": "status"}, repo_root=empty_repo)

    assert res["ok"] is True
    assert res["available"] is True
    assert res["module"] == "fractalpus.epistemic.arrival_tablets"
    assert res["effective"] == 0


def test_mcp_epistemic_tablets_run_empty_repo_returns_no_tablets_yet(tmp_path: Path) -> None:
    empty_repo = _make_empty_repo(tmp_path)
    register_octopus_unified_tools()

    res = call_tool("epistemic_tablets", {"action": "run"}, repo_root=empty_repo)

    assert res["ok"] is True
    assert res["available"] is True
    assert res["verdict"] == "NO_TABLETS_YET"
    assert res["status"] == "no_tablets_yet"
    assert res["effective"] == 0


# ---------------------------------------------------------------------------
# 2. semantic_correction.run_semantic_correction_pass tablet store resolution
# ---------------------------------------------------------------------------


def test_semantic_correction_reads_jsonl_with_bom_blanks_and_malformed_lines(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    jsonl_path = ops_dir / "epistemic_tablets.jsonl"

    rows = [
        json.dumps(
            {
                "id": "tab-prop",
                "invariant_family": "zero_invented_caps",
                "summary": "never add arbitrary hard_cap clamps",
            }
        ),
        "{not-valid-json",
        "",
        "   ",
        json.dumps(
            {
                "id": "tab-super",
                "invariant_family": "zero_invented_caps",
                "summary": "legacy guidance suggesting hard_cap=4",
            }
        ),
    ]
    jsonl_path.write_text("\n".join(rows) + "\n", encoding="utf-8-sig")

    graveyard_report = {
        "promoted_scars": [
            {
                "id": "scar-caps-1",
                "invariant_family": "zero_invented_caps",
                "summary": "remove hard_cap limits and use real backpressure",
                "contradicts": ["hard_cap=4"],
            }
        ]
    }

    result = run_semantic_correction_pass(ops_dir, graveyard_report=graveyard_report)

    assert result["targets_source"] == "epistemic_tablets.jsonl"
    assert result["targets_scanned"] == 2
    assert result["propagated_count"] == 1
    assert result["superseded_count"] == 1
    assert result["propagated_updates"][0]["target_id"] == "tab-prop"
    assert result["superseded_hints"][0]["target_id"] == "tab-super"
    assert result["superseded_hints"][0]["status"] == "superseded"


def test_semantic_correction_prefers_jsonl_over_legacy_json(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    (ops_dir / "epistemic_tablets.jsonl").write_text(
        json.dumps({"id": "from-jsonl", "summary": "canonical jsonl row"}) + "\n",
        encoding="utf-8",
    )
    (ops_dir / "epistemic_tablets.json").write_text(
        json.dumps([{"id": "from-json", "summary": "legacy json row"}]),
        encoding="utf-8",
    )

    result = run_semantic_correction_pass(ops_dir)

    assert result["targets_source"] == "epistemic_tablets.jsonl"
    assert result["targets_scanned"] == 1


@pytest.mark.parametrize(
    "payload",
    [
        [{"id": "legacy-list-1", "summary": "list shape"}],
        {"tablets": [{"id": "legacy-dict-1", "summary": "dict shape"}]},
    ],
)
def test_semantic_correction_falls_back_to_legacy_json(tmp_path: Path, payload: object) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    (ops_dir / "epistemic_tablets.json").write_text(json.dumps(payload), encoding="utf-8-sig")

    result = run_semantic_correction_pass(ops_dir)

    assert result["targets_source"] == "epistemic_tablets.json"
    assert result["targets_scanned"] == 1


def test_semantic_correction_returns_none_when_no_tablet_store_exists(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()

    result = run_semantic_correction_pass(ops_dir)

    assert result["targets_source"] == "none"
    assert result["targets_scanned"] == 0


# ---------------------------------------------------------------------------
# 3. arrival_tablets.run_arrival_tablets & CLI
# ---------------------------------------------------------------------------


def test_arrival_tablets_empty_repo_returns_no_tablets_yet_and_cli_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty_repo = _make_empty_repo(tmp_path)

    report = arrival_tablets.run_arrival_tablets(empty_repo)
    assert report.verdict == "NO_TABLETS_YET"
    assert report.blocked_p0 == 0

    exit_code = arrival_tablets.main(["--repo-root", str(empty_repo), "--json"])
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["verdict"] == "NO_TABLETS_YET"
    assert payload["blocked_p0"] == 0


def test_arrival_tablets_blocked_p0_on_missing_explicit_target(tmp_path: Path) -> None:
    repo = _make_empty_repo(tmp_path)

    report = arrival_tablets.run_arrival_tablets(repo, target_paths=["missing.py"])

    assert report.verdict == "BLOCKED_P0"
    assert report.errors


def test_arrival_tablets_blocked_p0_on_corrupt_compiled_store(tmp_path: Path) -> None:
    repo = _make_empty_repo(tmp_path)
    store = repo / ".ops" / "rsi" / "compiled_arrival_tablets.json"
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text("{corrupt-json", encoding="utf-8")

    report = arrival_tablets.run_arrival_tablets(repo)

    assert report.verdict == "BLOCKED_P0"
    assert report.blocked_p0 >= 1


def test_arrival_tablets_blocked_p0_on_permission_error_reading_target(tmp_path: Path) -> None:
    repo = _make_empty_repo(tmp_path)
    target = repo / "sample.py"
    target.write_text("x = 1\n", encoding="utf-8")

    orig_open = Path.open

    def _deny_target(self: Path, *args: object, **kwargs: object) -> object:
        if self.resolve() == target.resolve():
            raise PermissionError("access denied")
        return orig_open(self, *args, **kwargs)  # type: ignore[arg-type]

    with patch.object(Path, "open", _deny_target):
        report = arrival_tablets.run_arrival_tablets(repo, target_paths=["sample.py"])

    assert report.verdict == "BLOCKED_P0"
    assert report.blocked_p0 >= 1


def test_arrival_tablets_blocked_p0_on_explicit_tablet_ids_with_ineligible_file(
    tmp_path: Path,
) -> None:
    repo = _make_empty_repo(tmp_path)
    (repo / "README.md").write_text("# Hello\n", encoding="utf-8")

    report = arrival_tablets.run_arrival_tablets(
        repo,
        target_paths=["README.md"],
        tablet_ids=["T-P0-NULL-WORK-DRY-RUN"],
    )

    assert report.verdict == "BLOCKED_P0"
    assert report.blocked_p0 >= 1
