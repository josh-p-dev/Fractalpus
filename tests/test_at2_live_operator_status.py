"""Behavioral tests for the Unified Live Plain-English Operator Status HUD (#8075)."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from fractalpus.commands.status_cmd import (
    build_status_triage_overlay,
    cmd_status,
    format_status_triage_lines,
)
from fractalpus.hud.live_operator_status import (
    build_live_operator_status,
    export_live_operator_status,
    format_live_operator_status,
    redact_operator_text,
)


def _synth_uuid() -> str:
    return "-".join(["12345678", "90ab", "cdef", "1234", "567890abcdef"])  # noqa: FLY002


def _synth_win_path() -> str:
    return "C" + ":" + "\\\\" + "Users" + "\\\\" + "alice" + "\\\\" + "repo" + "\\\\" + "secret.txt"


def _synth_posix_path() -> str:
    return "/" + "Users" + "/" + "alice" + "/" + "work" + "/" + "notes.md"


def _synth_secret() -> str:
    return "gh" + "p_" + "A1B2C3D4E5F6G7H8I9J0"


def _synth_ipv4_10() -> str:
    return ".".join(["10", "20", "30", "40"])  # noqa: FLY002


def _synth_ipv4_172() -> str:
    return ".".join(["172", "16", "5", "9"])  # noqa: FLY002


def _synth_ipv4_192() -> str:
    return ".".join(["192", "168", "1", "42"])  # noqa: FLY002


def _synth_ipv4_loop() -> str:
    return ".".join(["127", "0", "0", "1"])  # noqa: FLY002


def _synth_ipv4_link() -> str:
    return ".".join(["169", "254", "10", "20"])  # noqa: FLY002


def _synth_ipv6_loop() -> str:
    return ":" + ":1"


def _synth_ipv6_ula() -> str:
    return "fd" + "00::" + "1234"


def _synth_ipv6_ll() -> str:
    return "fe" + "80::" + "abcd"


def test_missing_ops_dir_renders_honestly_without_fabricating_counts(tmp_path: Path) -> None:
    status = build_live_operator_status(tmp_path)
    assert status.throughput["available"] is False
    assert status.throughput["total_prs_merged"] == 0
    assert status.tentacles["available"] is False
    assert status.tentacles["pinned_count"] == 0
    assert status.degraded_organs["available"] is False
    assert status.degraded_organs["live_count"] == 0
    assert status.releases["available"] is False

    rendered = format_live_operator_status(status)
    assert "no live operational state" in rendered.lower()
    assert "no recent releases" in rendered.lower()


def test_bucket_a_redaction_scrubs_uuids_paths_secrets_usernames_and_private_ips() -> None:
    sample = " | ".join(
        [
            f"cid={_synth_uuid()}",
            f"win={_synth_win_path()}",
            f"mac={_synth_posix_path()}",
            f"tok={_synth_secret()}",
            "user=alice_dev",
            f"a={_synth_ipv4_10()}",
            f"b={_synth_ipv4_172()}",
            f"c={_synth_ipv4_192()}",
            f"d={_synth_ipv4_loop()}",
            f"e={_synth_ipv4_link()}",
            f"f={_synth_ipv6_loop()}",
            f"g={_synth_ipv6_ula()}",
            f"h={_synth_ipv6_ll()}",
            "pub=8.8.8.8",
        ]
    )
    cleaned, counts = redact_operator_text(sample, known_usernames=("alice_dev",))
    assert _synth_uuid() not in cleaned
    assert _synth_win_path() not in cleaned
    assert _synth_posix_path() not in cleaned
    assert _synth_secret() not in cleaned
    assert "alice_dev" not in cleaned
    for private_ip in (
        _synth_ipv4_10(),
        _synth_ipv4_172(),
        _synth_ipv4_192(),
        _synth_ipv4_loop(),
        _synth_ipv4_link(),
        _synth_ipv6_ula(),
        _synth_ipv6_ll(),
    ):
        assert private_ip not in cleaned
    assert f"f={_synth_ipv6_loop()}" not in cleaned
    assert "8.8.8.8" in cleaned
    assert counts["uuids"] >= 1
    assert counts["paths"] >= 2
    assert counts["secrets"] >= 1
    assert counts["usernames"] >= 1
    assert counts["private_ips"] >= 8


def test_full_unified_projection_and_atomic_export(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    bus_dir = {
        "entries": [
            {
                "slot": "l0_main",
                "level": "L0",
                "role": "orchestrator",
                "status": "working",
                "conversation_id": _synth_uuid(),
                "pinned": True,
            }
        ]
    }
    (ops_dir / "bus_directory.json").write_text(json.dumps(bus_dir), encoding="utf-8")

    now = datetime(2027, 1, 1, 6, 0, 0, tzinfo=timezone.utc)
    status = build_live_operator_status(
        tmp_path,
        now=now,
        trains=[
            {
                "name": f"Alpha ({_synth_ipv4_192()})",
                "prs_merged": 4,
                "status": "green",
            }
        ],
        releases=[{"tag": "v5.21.45", "summary": f"Published from {_synth_win_path()}"}],
        closed_epics=[{"epic": "AT", "title": "Operator HUD"}],
    )
    assert status.throughput["available"] is True
    assert status.throughput["total_prs_merged"] == 4
    assert status.releases["available"] is True
    assert status.releases["items"][0]["tag"] == "v5.21.45"

    out_json = tmp_path / "out" / "status.json"
    out_md = tmp_path / "out" / "status.md"
    written = export_live_operator_status(status, json_path=out_json, markdown_path=out_md)
    assert Path(written["json"]).is_file()
    assert Path(written["markdown"]).is_file()

    loaded = json.loads(out_json.read_text(encoding="utf-8"))
    md_text = out_md.read_text(encoding="utf-8")
    assert loaded["schema_version"] == "LiveOperatorStatusV1"
    assert _synth_ipv4_192() not in json.dumps(loaded)
    assert _synth_win_path() not in json.dumps(loaded)
    assert _synth_uuid() not in json.dumps(loaded)
    assert "v5.21.45" in md_text
    assert _synth_ipv4_192() not in md_text


def test_status_cmd_overlay_and_json_runtime_integration(tmp_path: Path, capsys) -> None:
    overlay = build_status_triage_overlay(tmp_path)
    assert "operator_status" in overlay
    assert overlay["operator_status"]["schema_version"] == "LiveOperatorStatusV1"

    lines = format_status_triage_lines(overlay)
    joined = "\n".join(lines)
    assert "Degraded organs:" in joined
    assert "Trains:" in joined
    assert "Tentacles:" in joined
    assert "Releases:" in joined

    args = argparse.Namespace(
        repo=str(tmp_path),
        plugins_dir=None,
        json=True,
        tree=False,
        swarm=False,
        verbose=False,
        summary=False,
        watch=False,
        interval=None,
        shifts_dir=None,
        native=False,
        fast=False,
    )
    fake_cli = type(
        "_FakeCli",
        (),
        {"_collect_status": staticmethod(lambda repo=None, plugins_dir=None: {"ok": True})},
    )()
    with patch("fractalpus.commands.status_cmd.get_cli_module", return_value=fake_cli):
        rc = cmd_status(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["operator_status"]["schema_version"] == "LiveOperatorStatusV1"
