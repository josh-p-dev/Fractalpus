"""Behavioral tests for fractalpus.octopus_ledger.census."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.octopus_ledger.census import (
    ORGAN_STATUSES,
    format_census_digest,
    run_organ_census,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = "\n".join(json.dumps(row) for row in rows) + "\n"
    path.write_text(payload, encoding="utf-8")


def test_real_repo_census() -> None:
    report = run_organ_census(REPO_ROOT)
    counts = report["counts"]

    assert counts["python_organs"] > 80
    assert counts["native_crates"] >= 1
    assert counts["python_organs"] + counts["native_crates"] == counts["total"]
    assert (
        counts["effective_live"]
        + counts["invoked_only"]
        + counts["wired_idle"]
        + counts["unwired"]
        == counts["total"]
    )

    organs = report["organs"]
    assert len(organs) == counts["total"]
    for organ in organs:
        assert organ["status"] in ORGAN_STATUSES

    # The CLI and bus dynamically load these cells from their respective registries.
    by_id = {organ["organ_id"]: organ for organ in organs}
    assert "scripts.fractalpus_cli" in by_id["fractalpus.commands.octopus_census_cell"]["reachable_from"]
    assert "fractalpus.bus" in by_id["fractalpus.bus.send"]["reachable_from"]

    banner = report["digest_banner"]
    assert isinstance(banner, str)
    assert len(banner) <= 200
    assert "\n" not in banner
    assert "\r" not in banner

    # Entire report must be JSON-serializable.
    serialized = json.dumps(report)
    assert json.loads(serialized)["schema_version"] == report["schema_version"]


def test_controlled_mini_repo_classification(tmp_path: Path) -> None:
    _write(
        tmp_path / "hooks" / "live_hook.py",
        "import fractalpus.alpha\nfrom fractalpus import gamma\n",
    )
    _write(
        tmp_path / "fractalpus" / "alpha.py",
        "import fractalpus.beta\n",
    )
    _write(
        tmp_path / "fractalpus" / "beta.py",
        "VALUE = 1\n",
    )
    _write(
        tmp_path / "fractalpus" / "gamma.py",
        "VALUE = 2\n",
    )
    _write(
        tmp_path / "fractalpus" / "orphan_organ.py",
        "UNUSED = True\n",
    )
    _write(
        tmp_path / "fractalpus-native" / "sample_crate" / "Cargo.toml",
        '[package]\nname = "sample_crate"\nversion = "0.1.0"\n',
    )
    _write_jsonl(
        tmp_path / ".ops" / "capability_ledger.jsonl",
        [
            {
                "organ_id": "fractalpus.alpha",
                "state": "invoked",
                "ts_utc": "2026-12-26T00:00:00Z",
                "latency_ms": 12.5,
            },
            {
                "organ_id": "fractalpus.alpha",
                "state": "effective",
                "ts_utc": "2026-12-26T00:00:01Z",
                "tokens_saved_est": 1500,
                "cost_usd_saved": 0.045,
            },
            {
                "capability_id": "fractalpus.beta",
                "state": "invoked",
                "timestamp_utc": "2026-12-26T00:00:02Z",
                "detail": {"latency_ms": 4.0},
            },
            {
                "capability_id": "pre-pr-verify",
                "state": "effective",
                "ts_utc": "2026-12-26T00:00:03Z",
                "tokens_saved_est": 200,
                "cost_usd_saved": 0.002,
            },
        ],
    )

    report = run_organ_census(tmp_path)
    by_id = {organ["organ_id"]: organ for organ in report["organs"]}

    assert by_id["fractalpus.alpha"]["status"] == "EFFECTIVE_LIVE"
    assert by_id["fractalpus.beta"]["status"] == "INVOKED_ONLY"
    assert by_id["fractalpus.gamma"]["status"] == "WIRED_IDLE"
    assert by_id["fractalpus.orphan_organ"]["status"] == "UNWIRED"

    assert "native.sample_crate" in by_id
    assert by_id["native.sample_crate"]["kind"] == "native_crate"

    autophagy_ids = {item["organ_id"] for item in report["autophagy_candidates"]}
    assert "fractalpus.orphan_organ" in autophagy_ids

    assert report["top_roi_organs"]
    assert report["top_roi_organs"][0]["organ_id"] == "fractalpus.alpha"

    ledger_only_ids = {
        item["capability_id"] for item in report["ledger_only_capabilities"]
    }
    assert "pre-pr-verify" in ledger_only_ids

    counts = report["counts"]
    assert counts["python_organs"] == 4
    assert counts["native_crates"] == 1
    assert counts["total"] == 5
    assert (
        counts["effective_live"]
        + counts["invoked_only"]
        + counts["wired_idle"]
        + counts["unwired"]
        == counts["total"]
    )


def test_digest_banner_bounds(tmp_path: Path) -> None:
    _write(
        tmp_path / "hooks" / "entry.py",
        "import fractalpus.one\n",
    )
    _write(tmp_path / "fractalpus" / "one.py", "X = 1\n")
    _write(tmp_path / "fractalpus" / "two.py", "Y = 2\n")
    _write_jsonl(
        tmp_path / ".ops" / "capability_ledger.jsonl",
        [
            {
                "organ_id": "fractalpus.one",
                "state": "effective",
                "ts_utc": "2026-12-26T00:00:00Z",
                "tokens_saved_est": 999999,
                "cost_usd_saved": 123.45,
            }
        ],
    )

    report = run_organ_census(tmp_path)
    for max_len in (200, 80, 40):
        banner = format_census_digest(report, max_len=max_len)
        assert isinstance(banner, str)
        assert len(banner) > 0
        assert len(banner) <= max_len
        assert "\n" not in banner
        assert "\r" not in banner


def test_status_filter_and_relative_dynamic_imports(tmp_path: Path) -> None:
    _write(
        tmp_path / "hooks" / "live_hook.py",
        'import importlib\nimportlib.import_module("fractalpus.dyn_mod")\n',
    )
    _write(
        tmp_path / "fractalpus" / "cli.py",
        "from .commands import entry\n",
    )
    _write(
        tmp_path / "fractalpus" / "commands" / "__init__.py",
        "",
    )
    _write(
        tmp_path / "fractalpus" / "commands" / "entry.py",
        "from .sub import helper\n",
    )
    _write(
        tmp_path / "fractalpus" / "commands" / "sub.py",
        "def helper() -> int:\n    return 42\n",
    )
    _write(
        tmp_path / "fractalpus" / "dyn_mod.py",
        "DYNAMIC = True\n",
    )
    _write(
        tmp_path / "fractalpus" / "dead_mod.py",
        "DEAD = True\n",
    )

    full = run_organ_census(tmp_path)
    full_by_id = {organ["organ_id"]: organ for organ in full["organs"]}

    assert full_by_id["fractalpus.commands.sub"]["wired"] is True
    assert full_by_id["fractalpus.commands.sub"]["reachable_from"] == ["fractalpus.cli"]
    assert full_by_id["fractalpus.commands.sub"]["status"] == "WIRED_IDLE"
    assert full_by_id["fractalpus.dyn_mod"]["wired"] is True
    assert full_by_id["fractalpus.dyn_mod"]["status"] == "WIRED_IDLE"
    assert full_by_id["fractalpus.dead_mod"]["wired"] is False
    assert full_by_id["fractalpus.dead_mod"]["status"] == "UNWIRED"

    filtered = run_organ_census(tmp_path, status_filter="UNWIRED")
    assert filtered["counts"] == full["counts"]
    assert len(filtered["organs"]) == full["counts"]["unwired"]
    assert all(organ["status"] == "UNWIRED" for organ in filtered["organs"])
    filtered_ids = {organ["organ_id"] for organ in filtered["organs"]}
    assert "fractalpus.dead_mod" in filtered_ids
    assert "fractalpus.commands.sub" not in filtered_ids
    assert "fractalpus.dyn_mod" not in filtered_ids

    _write(tmp_path / "fractalpus" / "commands" / "entry.py", "")
    without_import = run_organ_census(tmp_path, status_filter="UNWIRED")
    assert "fractalpus.commands.sub" in {row["organ_id"] for row in without_import["organs"]}


def test_entrypoints_do_not_wire_unregistered_siblings(tmp_path: Path) -> None:
    package = tmp_path / "fractalpus"
    _write(package / "mcp_server" / "server.py", "from . import registered\n")
    _write(package / "mcp_server" / "registered.py", "")
    _write(package / "autopilot" / "__init__.py", "from . import supervisor\n")
    _write(package / "autopilot" / "supervisor.py", "")
    _write(package / "bus" / "__init__.py", "from . import send\n")
    _write(package / "bus" / "send.py", "")
    siblings = ("mcp_server", "commands", "octopus_ledger", "smartscripts", "bus", "autopilot")
    for folder in siblings:
        _write(package / folder / "orphan.py", "UNREGISTERED = True\n")
    _write(package / "octopus_orphan.py", "")

    rows = {row["organ_id"]: row for row in run_organ_census(tmp_path)["organs"]}
    assert rows["fractalpus.mcp_server.registered"]["reachable_from"] == [
        "fractalpus.mcp_server.server"
    ]
    assert rows["fractalpus.autopilot.supervisor"]["reachable_from"] == ["fractalpus.autopilot"]
    assert rows["fractalpus.bus.send"]["reachable_from"] == ["fractalpus.bus"]
    orphans = {f"fractalpus.{folder}.orphan" for folder in siblings}
    orphans.add("fractalpus.octopus_orphan")
    for module_id in orphans:
        assert rows[module_id]["status"] == "UNWIRED", module_id
        assert rows[module_id]["reachable_from"] == [], module_id
