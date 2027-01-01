"""Behavioral tests for DV-2 #8646 Goose Cockpit Live E2E Crucible."""

from __future__ import annotations

import json
import re
from pathlib import Path

from fractalpus.crucibles.goose_cockpit_live_e2e_crucible import (
    ORGAN_ID,
    SCHEMA_VERSION,
    main,
    run_goose_cockpit_live_e2e_crucible,
)
from fractalpus.mission_control.multi_repo_cockpit import (
    collect_multi_repo_cockpit,
    render_multi_repo_cockpit_html,
    render_multi_repo_cockpit_plain,
)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def test_run_crucible_writes_atomic_receipt_and_passes_invariants(tmp_path: Path) -> None:
    out_path = tmp_path / "receipt.json"
    receipt = run_goose_cockpit_live_e2e_crucible(receipt_path=out_path)

    assert receipt.ok is True
    assert receipt.schema_version == SCHEMA_VERSION
    assert receipt.organ_id == ORGAN_ID
    assert receipt.repos_rendered == 3
    assert receipt.xss_neutralized is True
    assert receipt.external_cdn_tags == 0
    assert receipt.jargon_leaks == 0
    assert receipt.xray_drilldown_ok is True
    assert receipt.eta_8277_absent is True
    assert receipt.empty_repo_ops_initialized is False

    assert out_path.is_file()
    persisted = json.loads(out_path.read_text(encoding="utf-8"))
    assert persisted == receipt.to_dict()


def test_multi_repo_cockpit_html_wrapper_is_self_contained_and_escaped(tmp_path: Path) -> None:
    bad_repo = tmp_path / "repo-xss"
    xss_script = '<script>alert("xss")</script>'
    xss_img = '"><img src=x onerror=alert(1)>'
    receipt_rel = ".ops/" + "receipts/xss.json"
    _write_json(
        bad_repo / ".ops" / "autopilot_daemon.json",
        {
            "status": "degraded",
            "head_sha": "deadbeef1234",
            "receipt_path": receipt_rel,
            "degraded_organs": {"guard": f"boom {xss_script} {xss_img}"},
            "last_errors": [],
        },
    )

    snapshot = collect_multi_repo_cockpit([bad_repo])
    html_doc = render_multi_repo_cockpit_html(snapshot, title="Live Test Cockpit")

    assert "Live Test Cockpit" in html_doc
    assert '<details class="xray-drawer">' in html_doc
    assert xss_script not in html_doc
    assert "<img src=x onerror=alert(1)>" not in html_doc
    assert "&lt;script&gt;" in html_doc
    assert re.search(r'<script[^>]+src=["\']?https?://', html_doc, re.IGNORECASE) is None
    assert re.search(r'<link[^>]+href=["\']?https?://', html_doc, re.IGNORECASE) is None
    assert "#8277" not in html_doc


def test_render_plain_translates_jargon_leaks_by_default(tmp_path: Path) -> None:
    repo = tmp_path / "repo-jargon"
    _write_json(
        repo / ".ops" / "autopilot_daemon.json",
        {
            "status": "degraded",
            "degraded_organs": {
                "guard": "pcp_card.json hit shift_budgets in L1-EXEC GUARD with conflict_cone"
            },
            "last_errors": [],
        },
    )

    snapshot = collect_multi_repo_cockpit([repo])
    plain = render_multi_repo_cockpit_plain(snapshot)

    assert "pcp_card" not in plain
    assert "shift_budgets" not in plain
    assert "L1-EXEC" not in plain
    assert "conflict_cone" not in plain
    assert "agent status card" in plain
    assert "session limits" in plain
    assert "coordinator safety check" in plain
    assert "file overlap check" in plain


def test_cli_main_exits_zero_and_writes_receipt(tmp_path: Path) -> None:
    out_path = tmp_path / "cli_receipt.json"
    exit_code = main(["--receipt", str(out_path)])
    assert exit_code == 0
    assert out_path.is_file()
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    assert payload["ok"] is True
    assert payload["repos_rendered"] == 3


def test_crucible_gen4_command_entrypoint_goose_cockpit(tmp_path: Path) -> None:
    import argparse

    from fractalpus.commands.crucible_gen4_cmd import cmd_crucible_gen4

    out_path = tmp_path / "cmd_receipt.json"
    args = argparse.Namespace(
        crucible_gen4_subcommand="goose-cockpit",
        receipt=str(out_path),
        json_out=True,
    )
    exit_code = cmd_crucible_gen4(args)
    assert exit_code == 0
    assert out_path.is_file()
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    assert payload["ok"] is True
    assert payload["repos_rendered"] == 3
    assert payload["xss_neutralized"] is True
    assert payload["external_cdn_tags"] == 0
    assert payload["jargon_leaks"] == 0
    assert payload["xray_drilldown_ok"] is True
    assert payload["eta_8277_absent"] is True
