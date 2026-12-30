"""Regression tests for all 5 Downstream Production CLI Rough Edges (#4547).

Covers:
1. ``fractalpus skill-config set`` repeatable ``--set key=value`` (dotted paths +
   type coercion + sibling preservation) and ``--json-file`` (including UTF-8 BOM),
   preserving ``--json-patch`` and ``--key``/``--value``.
2. ``fractalpus board create`` and ``board link`` accepting ``--parent`` as an
   alias for ``--epic``, plus one-shot atomic create-and-link.
3. ``fractalpus memory tablets --json`` on empty/missing ``.ops/`` stores AND
   populated tablet registries (fixing the ``ops_rsi_cell.py`` ``TypeError``).
4. ``fractalpus contradiction-scan`` precision in ``--mode offline`` (positive
   semantic/negation/value contradictions AND negative non-contradictions) plus
   hard per-call / per-stage timeouts and periodic progress heartbeats in
   ``--mode auto`` (never hanging indefinitely).
5. First-class atomic ``fractalpus bus rotate`` and ``rotate-shift`` alias
   handling ``launch-one -> rebind -> retire --no-recursive`` with ``--dry-run``
   and clear ``--help``.
"""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.board_cells import cli as board_cli
from fractalpus.bus.rotate import run_atomic_rotate
from fractalpus.commands import skill_config_cmd
from fractalpus.commands.cli_cells import ops_rsi_cell
from fractalpus.consolidation.contradiction_detector import detect_contradictions
from fractalpus.federated_tablets import FederatedBundle

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "fractalpus.cli", *args],
        cwd=str(cwd or REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


# ---------------------------------------------------------------------------
# 1. skill-config set: --set key=value (dotted paths) & --json-file
# ---------------------------------------------------------------------------


def test_skill_config_set_repeatable_dotted_and_coercion(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    skill_config_cmd.register_parser(sub)

    args = parser.parse_args(
        [
            "skill-config",
            "set",
            "smartscripts",
            "--repo-root",
            str(tmp_path),
            "--set",
            "adhoc_interceptor.mode=enforce",
            "--set",
            "adhoc_interceptor.enabled=true",
            "--set",
            "adhoc_interceptor.threshold=3",
            "--set",
            "label=plain-text",
            "--json",
        ]
    )
    rc = args.func(args)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    cfg = out["config"]
    assert cfg["adhoc_interceptor"] == {
        "mode": "enforce",
        "enabled": True,
        "threshold": 3,
    }
    assert cfg["label"] == "plain-text"

    # Second dotted --set must preserve sibling nested keys rather than clobbering them.
    args2 = parser.parse_args(
        [
            "skill-config",
            "set",
            "smartscripts",
            "--repo-root",
            str(tmp_path),
            "--set",
            "adhoc_interceptor.mode=warn",
            "--json",
        ]
    )
    rc2 = args2.func(args2)
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["config"]["adhoc_interceptor"] == {
        "mode": "warn",
        "enabled": True,
        "threshold": 3,
    }


def test_skill_config_set_json_file_utf8_bom_and_json_patch_preserved(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    patch_file = tmp_path / "patch.json"
    # UTF-8 with BOM (common from Windows PowerShell Set-Content / Out-File)
    patch_file.write_bytes(
        b"\xef\xbb\xbf"
        + json.dumps({"adhoc_interceptor": {"mode": "enforce"}, "count": 7}).encode("utf-8")
    )

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    skill_config_cmd.register_parser(sub)

    args = parser.parse_args(
        [
            "skill-config",
            "set",
            "smartscripts",
            "--repo-root",
            str(tmp_path),
            "--json-file",
            str(patch_file),
            "--json-patch",
            '{"extra": true}',
            "--json",
        ]
    )
    rc = args.func(args)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["config"]["adhoc_interceptor"]["mode"] == "enforce"
    assert out["config"]["count"] == 7
    assert out["config"]["extra"] is True


def test_skill_config_set_rejects_malformed_set_assignment(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    skill_config_cmd.register_parser(sub)

    args = parser.parse_args(
        [
            "skill-config",
            "set",
            "smartscripts",
            "--repo-root",
            str(tmp_path),
            "--set",
            "missing_equals_sign",
        ]
    )
    rc = args.func(args)
    assert rc == 2
    assert "expected KEY=VALUE" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 2. board create & board link: --parent alias + one-shot create-and-link
# ---------------------------------------------------------------------------


def test_board_create_and_link_accept_parent_alias() -> None:
    parser = board_cli._build_parser("fractalpus board")

    create_args = parser.parse_args(
        ["create", "--title", "Child ticket", "--parent", "4542", "--dry-run"]
    )
    assert create_args.epic == 4542

    link_args = parser.parse_args(["link", "--parent", "4542", "--issue", "4547"])
    assert link_args.epic == 4542
    assert link_args.issue == 4547


def test_board_create_with_parent_links_atomically_in_one_shot(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus.board_cells import lifecycle

    linked_calls: list[dict[str, Any]] = []

    monkeypatch.setattr(lifecycle, "_facade_attr", lambda name, default=None: {
        "resolve_repo": lambda r: "owner/repo",
        "run_gh": lambda cmd, stdin_text=None: "https://github.com/owner/repo/issues/901",
        "_get_issue_node": lambda repo, num: {
            "id": f"NODE_{num}",
            "number": num,
            "url": f"https://github.com/owner/repo/issues/{num}",
        },
        "link_subissue": lambda parent_id, child_id, **kw: (
            linked_calls.append({"parent_id": parent_id, "child_id": child_id, **kw})
            or {"linked": True, "already_linked": False}
        ),
        "check_duplicate_before_create": lambda *a, **kw: {"is_duplicate": False},
    }.get(name, default))

    parser = board_cli._build_parser("fractalpus board")
    args = parser.parse_args(["create", "--title", "One-shot child", "--parent", "4542"])
    rc = lifecycle.cmd_create(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["number"] == 901
    assert payload["epic"] == 4542
    assert len(linked_calls) == 1
    assert linked_calls[0]["parent_id"] == "NODE_4542"
    assert linked_calls[0]["child_id"] == "NODE_901"
    assert linked_calls[0]["epic_number"] == 4542
    assert linked_calls[0]["child_number"] == 901


# ---------------------------------------------------------------------------
# 3. memory tablets --json on fresh/empty AND populated .ops/ stores
# ---------------------------------------------------------------------------


def test_memory_tablets_json_empty_and_missing_store(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing_dir = tmp_path / ".ops" / "tablets"
    rc = ops_rsi_cell.cmd_tablets(argparse.Namespace(registry_dir=str(missing_dir), json=True))
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["registry_exists"] is False
    assert payload["bundle_count"] == 0
    assert payload["bundles"] == []

    # Now create an empty directory and verify again.
    missing_dir.mkdir(parents=True)
    rc2 = ops_rsi_cell.cmd_tablets(argparse.Namespace(registry_dir=str(missing_dir), json=True))
    assert rc2 == 0
    payload2 = json.loads(capsys.readouterr().out)
    assert payload2["ok"] is True
    assert payload2["registry_exists"] is True
    assert payload2["bundle_count"] == 0


def test_memory_tablets_json_populated_store(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reg_dir = tmp_path / ".ops" / "tablets"
    reg_dir.mkdir(parents=True)
    scar_bundle = FederatedBundle.create(
        artifact_type="graveyard_scar",
        publisher_id="fractalpus-test",
        reason="Regression test scar",
        expiry_utc="2030-01-01T00:00:00Z",
        scope_tags=["cli", "regression"],
        payload={
            "scar_id": "cli-tablets-empty-store-01",
            "hypothesis": "FederatedRegistry takes keyword-only args.",
            "failure_mode": "TypeError on positional reg_dir argument",
            "failing_witness": {"command": "fractalpus memory tablets --json", "exit_code": 1},
            "domain_tags": ["cli", "tablets"],
        },
    )
    tablet_bundle = FederatedBundle.create(
        artifact_type="knowledge_tablet",
        publisher_id="fractalpus-test",
        reason="Regression test tablet",
        expiry_utc="2030-01-01T00:00:00Z",
        scope_tags=["cli", "regression"],
        payload={
            "rule_id": "cli-tablets-zero-trust-01",
            "statement": "Knowledge tablets require local verification before admission.",
            "mechanism": "FederatedRegistry marks unverified tablets as rejected_local_check.",
            "counterexamples": [],
            "verifier_suite": [{"check": "memory_tablets_populated", "expect": "exit_0"}],
            "domain_tags": ["cli", "tablets"],
        },
    )
    (reg_dir / "scar_01.json").write_text(scar_bundle.to_canonical_json() + "\n", encoding="utf-8")
    (reg_dir / "tablet_01.json").write_text(tablet_bundle.to_canonical_json() + "\n", encoding="utf-8")

    rc = ops_rsi_cell.cmd_tablets(argparse.Namespace(registry_dir=str(reg_dir), json=True))
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["registry_exists"] is True
    assert payload["bundle_count"] == 1
    assert payload["total_records"] == 2
    assert payload["sync"]["admitted"] == 1
    assert payload["sync"]["rejected_local_check"] == 1
    assert payload["bundles"][0]["bundle_id"] == scar_bundle.bundle_id


# ---------------------------------------------------------------------------
# 4. contradiction-scan: offline precision & auto timeout + heartbeat
# ---------------------------------------------------------------------------


def test_contradiction_scan_offline_precision_positive_and_negative(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text(
        "# Rules\n\n"
        "- Never commit secrets, API tokens, or credentials to git.\n"
        "- Keep parallel workers unlimited by default; govern via RAM/CPU backpressure.\n"
        "- Always set adhoc_interceptor.mode=enforce for production swarms.\n"
        "- Keep zero-cost local unit checks fast on every commit.\n",
        encoding="utf-8",
    )

    # Positive 1: semantic antonym contradiction
    rep_pos1 = detect_contradictions(
        ["Throttle simultaneous worker slots with a fixed hard ceiling of four."],
        repo_root=tmp_path,
        surfaces=("AGENTS.md",),
        mode="offline",
        include_philosophy_audit=False,
    )
    assert rep_pos1.summary["direct_contradiction"] >= 1

    # Positive 2: explicit key=value contradiction
    rep_pos2 = detect_contradictions(
        ["Configure adhoc_interceptor.mode=disabled for production swarms."],
        repo_root=tmp_path,
        surfaces=("AGENTS.md",),
        mode="offline",
        include_philosophy_audit=False,
    )
    assert rep_pos2.summary["direct_contradiction"] >= 1

    # Negative: unrelated policies sharing coarse keywords ("local", "default", "zero-cost", "commit")
    # must NOT produce false-positive contradictions!
    rep_neg = detect_contradictions(
        [
            "Format markdown documentation tables with aligned columns in local previews.",
            "Enable zero-friction onboarding prompts for new contributors.",
            "Keep default log timestamps in ISO-8601 UTC format.",
        ],
        repo_root=tmp_path,
        surfaces=("AGENTS.md",),
        mode="offline",
        include_philosophy_audit=False,
    )
    assert rep_neg.conflicts == ()
    assert rep_neg.summary["direct_contradiction"] == 0
    assert rep_neg.summary["partial_scope_conflict"] == 0


def test_contradiction_scan_auto_stage_timeout_and_heartbeat_never_hangs(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text(
        "# Rules\n\n"
        "- Never push directly to main; always use feature branches and PRs.\n"
        "- Keep parallel workers unlimited by default.\n",
        encoding="utf-8",
    )

    def hanging_s1(_payload: dict[str, Any]) -> dict[str, Any]:
        time.sleep(5.0)
        return {"classification": "direct_contradiction", "confidence": 0.9}

    hb_buf = io.StringIO()
    t0 = time.monotonic()
    report = detect_contradictions(
        [
            "Allow pushing commits directly to main without a pull request.",
            "Throttle simultaneous worker slots with a fixed hard ceiling of four.",
        ],
        repo_root=tmp_path,
        surfaces=("AGENTS.md",),
        mode="auto",
        s1_client=hanging_s1,
        include_philosophy_audit=False,
        stage_timeout_s=0.35,
        call_timeout_s=0.15,
        heartbeat_interval_s=0.05,
        progress_stream=hb_buf,
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 3.0, f"contradiction-scan hung for {elapsed:.2f}s despite stage_timeout_s=0.35"
    assert any("TimeoutError" in w or "stage_timeout_fallback" in w for w in report.warnings)
    assert "[contradiction-scan] stage=judge" in hb_buf.getvalue()
    assert report.summary["direct_contradiction"] >= 1


# ---------------------------------------------------------------------------
# 5. First-class atomic fractalpus bus rotate / rotate-shift
# ---------------------------------------------------------------------------


def test_bus_rotate_and_rotate_shift_help_and_dry_run_cli(tmp_path: Path) -> None:
    for verb in ("rotate", "rotate-shift"):
        help_res = _run_cli("bus", verb, "--help")
        assert help_res.returncode == 0, help_res.stderr
        assert "--dry-run" in help_res.stdout
        assert "--from-cid" in help_res.stdout

        dry_res = _run_cli(
            "bus",
            verb,
            "--from-cid",
            "11111111-1111-1111-1111-111111111111",
            "--repo-root",
            str(tmp_path),
            "--dry-run",
        )
        assert dry_res.returncode == 0, f"{verb} failed: {dry_res.stderr}"
        payload = json.loads(dry_res.stdout)
        assert payload["ok"] is True
        assert payload["mode"] == "atomic_rotate"
        assert payload["dry_run"] is True
        assert payload["recursive"] is False
        step_names = [s["step"] for s in payload["steps"]]
        assert step_names == ["launch-one", "rebind", "retire"]
        retire_step = payload["steps"][2]
        assert retire_step["recursive"] is False
        assert retire_step["archive"] is True


def test_bus_atomic_rotate_live_order_and_abort_on_launch_failure() -> None:
    order: list[str] = []

    def fake_launch(**_kw: Any) -> dict[str, Any]:
        order.append("launch-one")
        return {"ok": True, "rc": 0, "conversation_id": "22222222-2222-2222-2222-222222222222"}

    def fake_rebind(**kw: Any) -> tuple[dict[str, Any], int]:
        order.append("rebind")
        assert kw["from_parent_cid"] == "11111111-1111-1111-1111-111111111111"
        assert kw["new_parent_cid"] == "22222222-2222-2222-2222-222222222222"
        return {"ok": True, "rebound": ["child-1"]}, 0

    def fake_retire(**kw: Any) -> dict[str, Any]:
        order.append("retire")
        assert kw["from_cid"] == "11111111-1111-1111-1111-111111111111"
        assert kw["recursive"] is False
        assert kw["archive"] is True
        return {"ok": True, "rc": 0}

    payload, rc = run_atomic_rotate(
        from_cid="11111111-1111-1111-1111-111111111111",
        launch_fn=fake_launch,
        rebind_fn=fake_rebind,
        retire_fn=fake_retire,
    )
    assert rc == 0
    assert payload["ok"] is True
    assert order == ["launch-one", "rebind", "retire"]

    # If launch-one fails, must abort BEFORE rebind/retire!
    order.clear()
    payload_fail, rc_fail = run_atomic_rotate(
        from_cid="11111111-1111-1111-1111-111111111111",
        launch_fn=lambda **_kw: {"ok": False, "rc": 1, "conversation_id": ""},
        rebind_fn=fake_rebind,
        retire_fn=fake_retire,
    )
    assert rc_fail == 1
    assert payload_fail["ok"] is False
    assert order == []
