"""Behavioral tests for the organism HUD telemetry collector and CLI command."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.commands.organism_hud_cmd import (
    COMMAND_SPEC,
    cmd_organism_hud,
    register_parser,
)
from fractalpus.rsi.organism_hud import (
    SCHEMA_VERSION,
    OrganismHudSnapshot,
    collect_organism_hud,
    render_organism_hud,
)

EXPECTED_TELEMETRY_KEYS = (
    "organ_activation_audit",
    "orphan_sweep_audit",
    "degraded_organs",
    "compounding_scorecard",
    "depot_parity",
    "multiseat",
    "release_version",
)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(json.dumps(row) for row in rows)
    if content:
        content += "\n"
    path.write_text(content, encoding="utf-8")


def _populate_healthy_workspace(root: Path, *, version: str = "4.12.0") -> None:
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "fractalpus"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    ops = root / ".ops"
    ops.mkdir(parents=True, exist_ok=True)

    _write_json(
        ops / "organ_activation_audit.json",
        {
            "active_count": 10,
            "total_count": 10,
            "summary": "10/10 ACTIVE_LIVE",
            "status": "ok",
            "organs": [
                {"name": f"organ_{i}", "status": "ACTIVE_LIVE"} for i in range(1, 11)
            ],
        },
    )
    _write_json(
        ops / "orphan_sweep_audit.json",
        {
            "orphan_count": 0,
            "swept_count": 0,
            "status": "ok",
        },
    )
    # Empty degraded_organs.jsonl => zero active degraded organs (zero rot).
    _write_jsonl(ops / "degraded_organs.jsonl", [])

    _write_jsonl(
        ops / "routing_ledger.jsonl",
        [
            {"ts": "2026-12-30T10:00:00Z", "tier": "s0_blood", "source": "blood", "event": "route"},
            {"ts": "2026-12-30T10:00:01Z", "tier": "s0_blood", "source": "blood", "event": "route"},
            {"ts": "2026-12-30T10:00:02Z", "tier": "s1_jev", "source": "jev", "event": "route"},
            {
                "ts": "2026-12-30T10:00:03Z",
                "tier": "s2_deepseek_floor",
                "source": "deepseek_floor",
                "event": "route",
            },
            {"ts": "2026-12-30T10:00:04Z", "tier": "s2_swarm", "source": "swarm", "event": "route"},
        ],
    )
    _write_json(
        ops / "depot_parity.json",
        {
            "in_parity": True,
            "ahead": 0,
            "behind": 0,
            "status": "ok",
        },
    )
    _write_json(
        ops / "win_multiseat_research_receipt.json",
        {
            "active_seats": 3,
            "max_seats": 4,
            "status": "ok",
        },
    )


def test_collect_organism_hud_minimal_empty_workspace_is_honest(tmp_path: Path) -> None:
    snapshot = collect_organism_hud(tmp_path)

    assert isinstance(snapshot, OrganismHudSnapshot)
    assert snapshot.schema_version == SCHEMA_VERSION
    assert isinstance(snapshot.elapsed_ms, float)
    assert 0.0 <= snapshot.elapsed_ms < 150.0

    for section_name in (
        "organ_activation_audit",
        "orphan_sweep_audit",
        "degraded_organs",
        "compounding_scorecard",
        "depot_parity",
        "multiseat",
    ):
        section = getattr(snapshot, section_name)
        assert section["status"] == "unavailable", (
            f"Expected {section_name} to be unavailable in empty workspace, got {section}"
        )

    assert snapshot.organ_activation_audit.get("active_live") != 10
    assert snapshot.release_version["status"] == "ok"
    assert snapshot.release_version["version"] == "n/a"


def test_collect_organism_hud_populated_telemetry_fixture(tmp_path: Path) -> None:
    _populate_healthy_workspace(tmp_path, version="4.12.3")

    snapshot = collect_organism_hud(tmp_path)

    assert isinstance(snapshot, OrganismHudSnapshot)
    assert isinstance(snapshot.elapsed_ms, float)
    assert 0.0 <= snapshot.elapsed_ms < 150.0

    organ_audit = snapshot.organ_activation_audit
    assert organ_audit["status"] == "ok"
    assert organ_audit["active_count"] == 10
    assert organ_audit["total_count"] == 10
    assert "10/10" in str(organ_audit.get("summary", "10/10 ACTIVE_LIVE"))

    orphan_audit = snapshot.orphan_sweep_audit
    assert orphan_audit["status"] == "ok"
    assert orphan_audit["orphan_count"] == 0

    degraded = snapshot.degraded_organs
    assert degraded["status"] == "ok"
    assert degraded["active_count"] == 0
    assert degraded["zero_rot"] is True

    scorecard = snapshot.compounding_scorecard
    assert scorecard["status"] == "ok"
    assert scorecard["total_events"] > 0
    for bucket in ("s0_blood", "s1_jev", "s2_deepseek_floor", "s2_swarm"):
        assert bucket in scorecard["systems"]
        assert scorecard["systems"][bucket]["count"] >= 1

    parity = snapshot.depot_parity
    assert parity["status"] == "ok"
    assert parity["in_parity"] is True

    multiseat = snapshot.multiseat
    assert multiseat["status"] == "ok"
    assert multiseat["active_seats"] == 3

    release = snapshot.release_version
    assert release["version"] == "4.12.3"


def test_collect_organism_hud_degraded_when_orphans_or_degraded_organs_present(
    tmp_path: Path,
) -> None:
    _populate_healthy_workspace(tmp_path)
    ops = tmp_path / ".ops"

    _write_json(
        ops / "orphan_sweep_audit.json",
        {
            "orphan_count": 2,
            "swept_count": 0,
        },
    )
    _write_jsonl(
        ops / "degraded_organs.jsonl",
        [
            {
                "utc": "2026-12-30T11:00:00Z",
                "organ": "gear_shifting",
                "error_type": "RuntimeError",
                "error": "boom",
                "count": 1,
            }
        ],
    )

    snapshot = collect_organism_hud(tmp_path)

    assert snapshot.orphan_sweep_audit["status"] == "degraded"
    assert snapshot.orphan_sweep_audit["orphan_count"] == 2
    assert snapshot.degraded_organs["status"] == "degraded"
    assert snapshot.degraded_organs["active_count"] >= 1
    assert snapshot.degraded_organs["zero_rot"] is False


def test_render_organism_hud_fits_one_screen_with_key_sections(tmp_path: Path) -> None:
    _populate_healthy_workspace(tmp_path, version="4.12.9")
    snapshot = collect_organism_hud(tmp_path)

    rendered = render_organism_hud(snapshot)
    lines = rendered.splitlines()

    assert 1 <= len(lines) <= 22
    assert "4.12.9" in rendered
    lowered = rendered.lower()
    assert "organ" in lowered
    assert "orphan" in lowered
    assert "degraded" in lowered or "rot" in lowered
    assert "parity" in lowered


def test_organism_hud_cli_spec_and_json_and_plain_modes(
    tmp_path: Path, capsys
) -> None:
    _populate_healthy_workspace(tmp_path, version="4.12.7")

    assert COMMAND_SPEC.name == "organism-hud"

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    register_parser(subparsers)

    # JSON mode
    json_args = parser.parse_args(["organism-hud", "--repo-root", str(tmp_path), "--json"])
    rc_json = cmd_organism_hud(json_args)
    assert rc_json == 0
    out_json = capsys.readouterr().out
    payload = json.loads(out_json)

    assert payload["schema_version"] == SCHEMA_VERSION
    assert "generated_utc" in payload
    assert isinstance(payload["elapsed_ms"], (int, float))
    for key in EXPECTED_TELEMETRY_KEYS:
        assert key in payload, f"Missing telemetry key {key!r} in CLI --json output"

    # Plain-English mode
    plain_args = parser.parse_args(["organism-hud", "--repo-root", str(tmp_path)])
    rc_plain = cmd_organism_hud(plain_args)
    assert rc_plain == 0
    out_plain = capsys.readouterr().out
    assert out_plain.strip()
    assert len(out_plain.splitlines()) <= 22
    assert "4.12.7" in out_plain


def test_organism_hud_live_command_discovery_and_dispatch(
    tmp_path: Path, capsys
) -> None:
    import fractalpus.commands as commands_pkg

    _populate_healthy_workspace(tmp_path, version="4.12.8")

    specs = commands_pkg.discover_commands()
    assert "organism-hud" in specs

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    specs["organism-hud"].register_parser(subparsers)

    args = parser.parse_args(["organism-hud", "--repo-root", str(tmp_path), "--json"])
    rc = args.func(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == SCHEMA_VERSION
    assert payload["release_version"]["version"] == "4.12.8"
    assert payload["organ_activation_audit"]["status"] == "ok"

