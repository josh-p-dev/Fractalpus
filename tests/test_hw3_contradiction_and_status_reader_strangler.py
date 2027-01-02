"""HW-3 (#9385) Strangler-Fig extraction tests for contradiction_detector & status_reader.

Verifies:
1. Helper modules are strictly <800 LOC with zero circular imports and Python 3.10+ UTC usage.
2. All extracted symbols are re-exported identically from the parent modules.
3. Direct behavioral tests for key extracted helpers on valid, empty, and malformed inputs.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus import status_reader as sr
from fractalpus.consolidation import contradiction_detector as cd
from fractalpus.strangler_cells import contradiction_detector_helpers as cd_h
from fractalpus.strangler_cells import status_reader_helpers as sr_h

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_helper_modules_line_counts_and_utc_invariant() -> None:
    import ast

    for rel in (
        "fractalpus/strangler_cells/contradiction_detector_helpers.py",
        "fractalpus/strangler_cells/status_reader_helpers.py",
    ):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        loc = len(text.splitlines())
        assert loc < 800, f"{rel} has {loc} LOC (must be <800)"
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "datetime":
                imported = {alias.name for alias in node.names}
                assert "UTC" not in imported, f"{rel} must use datetime.timezone.utc"


def test_no_circular_imports_in_fresh_interpreter() -> None:
    for module in (
        "fractalpus.strangler_cells.contradiction_detector_helpers",
        "fractalpus.strangler_cells.status_reader_helpers",
        "fractalpus.consolidation.contradiction_detector",
        "fractalpus.status_reader",
    ):
        proc = subprocess.run(
            [sys.executable, "-c", f"import {module}"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"Failed importing {module}: {proc.stderr}"


def test_contradiction_detector_reexports_identity() -> None:
    for name in cd_h.__all__:
        assert hasattr(cd, name), f"Missing re-export {name} on contradiction_detector"
        assert getattr(cd, name) is getattr(cd_h, name), f"Re-export mismatch for {name}"


def test_status_reader_reexports_identity() -> None:
    for name in sr_h.__all__:
        assert hasattr(sr, name), f"Missing re-export {name} on status_reader"
        assert getattr(sr, name) is getattr(sr_h, name), f"Re-export mismatch for {name}"


def test_contradiction_detector_helpers_behavior(tmp_path: Path) -> None:
    # _utc_now_iso & _stable_id
    ts = cd_h._utc_now_iso()
    assert "T" in ts and ("+00:00" in ts or ts.endswith("Z"))
    assert cd_h._stable_id("b", "x", "y") == cd_h._stable_id("b", "x", "y")
    assert cd_h._stable_id("b", "x", "y") != cd_h._stable_id("b", "x", "z")

    # _normalize_surface_name & _clean_markdown_line
    assert cd_h._normalize_surface_name("AGENTS.md")
    assert cd_h._clean_markdown_line("  - **Always** verify  ") != ""
    assert cd_h._clean_markdown_line("") == ""

    # _extract_tokens & _detect_polarity
    assert cd_h._extract_tokens("") == frozenset()
    assert cd_h._detect_polarity("") in {"affirmative", "negative", "neutral"}
    assert cd_h._detect_polarity("Never force-push to main.") == "forbid"

    # _scope_relation
    assert cd_h._scope_relation((), ())

    # _extract_beliefs_from_markdown & _extract_beliefs_from_json
    md_file = tmp_path / "AGENTS.md"
    md_file.write_text("# Rules\n- Never commit secrets to git.\n- Always run tests.\n", encoding="utf-8")
    md_beliefs = cd_h._extract_beliefs_from_markdown(md_file, "AGENTS.md", "agents_md")
    assert isinstance(md_beliefs, list)

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    assert cd_h._extract_beliefs_from_json(bad_json, "bad.json", "json_surface") == []

    good_json = tmp_path / "good.json"
    good_json.write_text(json.dumps({"rule": "Always keep helper modules under 800 lines."}), encoding="utf-8")
    assert isinstance(cd_h._extract_beliefs_from_json(good_json, "good.json", "json_surface"), list)


def test_status_reader_helpers_behavior(tmp_path: Path) -> None:
    # _sanitize_cost
    assert sr_h._sanitize_cost(None) is None
    assert sr_h._sanitize_cost("not-a-number") is None
    assert sr_h._sanitize_cost(float("nan")) is None
    assert sr_h._sanitize_cost(0.25) == 0.25

    # _parse_iso_epoch
    assert sr_h._parse_iso_epoch(None) is None
    assert sr_h._parse_iso_epoch("invalid") is None
    assert sr_h._parse_iso_epoch("2027-01-01T00:00:00Z") is not None

    # _clean_text & _extract_event_summary
    assert sr_h._clean_text(None) == ""
    assert sr_h._clean_text("  hello world  ") == "hello world"
    assert isinstance(sr_h._extract_event_summary({"summary": "done"}), str)

    # _read_json_file on missing & malformed files
    data, status, err = sr_h._read_json_file(tmp_path / "missing.json")
    assert data is None and status == "missing" and err is None

    bad = tmp_path / "bad.json"
    bad.write_text("{bad", encoding="utf-8")
    data2, status2, err2 = sr_h._read_json_file(bad)
    assert data2 is None and status2 != "ok" and err2 is not None

    good = tmp_path / "good.json"
    good.write_text(json.dumps({"ok": True}), encoding="utf-8")
    data3, status3, err3 = sr_h._read_json_file(good)
    assert data3 == {"ok": True} and status3 == "ok" and err3 is None

    # _discover_shift_files on missing directory
    assert sr_h._discover_shift_files(tmp_path / "nope") == []
    assert sr_h._is_genuine_shift_card_filename("README.md") is False


def test_live_entrypoint_contradiction_scan_cli(tmp_path: Path, capsys) -> None:
    """Invoke live entrypoint fractalpus.cli -> contradiction-scan -> contradiction_detector_helpers."""
    from fractalpus import cli

    agents = tmp_path / "AGENTS.md"
    agents.write_text(
        "# Rules\n- Never force-push directly to main.\n- Always run tests before merging.\n",
        encoding="utf-8",
    )

    rc = cli.main(
        [
            "contradiction-scan",
            "run",
            "--repo-root",
            str(tmp_path),
            "--surface",
            "AGENTS.md",
            "--candidate",
            "Always force-push directly to main.",
            "--mode",
            "offline",
            "--no-write",
            "--json",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    payload = json.loads(out)
    assert payload["schema_version"] == "ContradictionReportV1"
    assert payload["beliefs_indexed"] >= 1
    assert payload["candidates_evaluated"] == 1
    assert payload["summary"].get("direct_contradiction", 0) >= 1


def test_live_entrypoint_status_cli(tmp_path: Path, capsys) -> None:
    """Invoke live entrypoint fractalpus.cli -> status -> status_reader -> status_reader_helpers."""
    from fractalpus import cli

    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)
    (ops_dir / "MISSION.json").write_text(
        json.dumps({"title": "HW3 live check", "status": "active", "objective": "verify status_reader_helpers"}),
        encoding="utf-8",
    )
    (shifts_dir / "shift-001.json").write_text(
        json.dumps({"shift_id": "shift-001", "status": "active", "cost_usd": 0.125}),
        encoding="utf-8",
    )

    rc = cli.main(
        [
            "status",
            "--repo",
            str(tmp_path),
            "--shifts-dir",
            str(shifts_dir),
            "--json",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    payload = json.loads(out)
    assert payload["schema_version"] == "status_view.v1"
    assert payload["mission"]["title"] == "HW3 live check"
    assert payload["mission"]["state"] == "active"

