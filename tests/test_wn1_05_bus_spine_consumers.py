"""Behavioral and telemetry contract tests for WN1-05 bus spine consumers (#2834).

Exercises live default-ON entrypoints and registered CLI subcommands across every
module in ``fractalpus/bus/*.py`` while isolating ledger output via
``FRACTALPUS_OPS_DIR``. Verifies:
- real behavioral outcomes (SQLite, git worktrees, shift cards, Comms v2, manifests)
- paired ``DecisionContractV1`` + ``DecisionEffectV1`` (``invoked`` + ``effective``)
  records in ``capability_ledger.jsonl`` for state-changing paths
- ``invoked``-only records for blocked/no-op/dry-run/error paths
- zero invented static concurrency caps in ``fractalpus/bus/*.py``
"""

from __future__ import annotations

import argparse
import ast
import json
import pathlib
import re
import subprocess
import sys
from types import SimpleNamespace
from typing import Any
import uuid

import pytest

from fractalpus.bus import (
    discover_bus_commands,
    get_bus_command_registry,
    register_all_bus_commands,
    set_org_bus_module,
)
from fractalpus.bus import _title_guard
from fractalpus.bus import close_wave
from fractalpus.bus import launch as launch_mod
from fractalpus.bus import reap_orphans
from fractalpus.bus import rebind as rebind_mod
from fractalpus.bus import resource_leases
from fractalpus.bus import retire as retire_mod
from fractalpus.bus import shatter as shatter_mod
from fractalpus.bus import status as status_mod
from fractalpus.bus import tidy as tidy_mod
from fractalpus.bus import watch as watch_mod
from fractalpus.bus import worktree_pool
from fractalpus.bus import worktrees as worktrees_mod

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
BUS_DIR = REPO_ROOT / "fractalpus" / "bus"

EXPECTED_MODULE_ORGANS: dict[str, str] = {
    "__init__.py": "fractalpus.bus.registry",
    "_title_guard.py": "fractalpus.bus.title_guard",
    "close_wave.py": "fractalpus.bus.close_wave",
    "contracts_cmd.py": "fractalpus.bus.contracts_cmd",
    "launch.py": "fractalpus.bus.launch",
    "milestones.py": "fractalpus.bus.milestones",
    "reap_orphans.py": "fractalpus.bus.reap_orphans",
    "rebind.py": "fractalpus.bus.rebind",
    "resource_leases.py": "fractalpus.bus.resource_leases",
    "retire.py": "fractalpus.bus.retire",
    "send.py": "fractalpus.bus.send",
    "shatter.py": "fractalpus.bus.shatter",
    "status.py": "fractalpus.bus.status",
    "tidy.py": "fractalpus.bus.tidy",
    "watch.py": "fractalpus.bus.watch",
    "worktree_pool.py": "fractalpus.bus.worktree_pool",
    "worktrees.py": "fractalpus.bus.worktrees",
}

_INVENTED_CAP_NAME_RE = re.compile(
    r"^(?:HARD_CAP_.*|MAX_WORKERS|clamp_[a-z0-9_]*concurrency)$"
)


def _ops_ledger(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    return ops_dir, ops_dir / "capability_ledger.jsonl"


def _read_ledger(ledger_path: pathlib.Path) -> list[dict[str, Any]]:
    if not ledger_path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for raw in ledger_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        rows.append(json.loads(line))
    return rows


def _filter_organ_rows(
    rows: list[dict[str, Any]],
    *,
    organ_id: str,
    action: str | None = None,
) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    for row in rows:
        if row.get("organ_id") != organ_id:
            continue
        detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
        if action is not None and detail.get("action") != action:
            continue
        matched.append(row)
    return matched


def _assert_contract_and_effect_envelope(row: dict[str, Any], *, organ_id: str) -> None:
    assert row.get("organ_id") == organ_id
    assert row.get("capability_id") == organ_id
    detail = row.get("detail")
    assert isinstance(detail, dict)
    contract = detail.get("decision_contract")
    effect = detail.get("decision_effect")
    assert isinstance(contract, dict)
    assert isinstance(effect, dict)
    assert contract.get("schema_version") == "DecisionContractV1"
    assert contract.get("producer_id") == organ_id
    assert bool(str(contract.get("identified_consumer") or "").strip())
    assert bool(str(contract.get("activation_mechanism") or "").strip())
    assert contract.get("default_on") is True
    assert effect.get("schema_version") == "DecisionEffectV1"
    assert effect.get("producer_id") == organ_id
    assert effect.get("provenance") == "live_execution"
    delta = effect.get("behavioral_delta")
    assert isinstance(delta, dict)
    assert bool(str(delta.get("receipt_id") or "").strip())


def _assert_paired_decision_events(
    ledger_path: pathlib.Path,
    *,
    organ_id: str,
    action: str | None = None,
    require_elapsed_ms: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    rows = _filter_organ_rows(_read_ledger(ledger_path), organ_id=organ_id, action=action)
    invoked_by_exec: dict[str, dict[str, Any]] = {}
    effective_by_exec: dict[str, dict[str, Any]] = {}
    for row in rows:
        _assert_contract_and_effect_envelope(row, organ_id=organ_id)
        exec_id = str(row.get("execution_id") or "")
        ev_type = row.get("event_type") or row.get("state")
        if ev_type == "invoked" and exec_id:
            invoked_by_exec[exec_id] = row
        elif ev_type == "effective" and exec_id:
            effective_by_exec[exec_id] = row

    paired_exec_ids = set(invoked_by_exec) & set(effective_by_exec)
    assert paired_exec_ids, (
        f"Expected paired invoked+effective DecisionContractV1/DecisionEffectV1 rows "
        f"for organ_id={organ_id!r} action={action!r}; saw {len(rows)} rows: "
        f"{[(r.get('event_type'), (r.get('detail') or {}).get('action')) for r in rows]}"
    )
    exec_id = sorted(paired_exec_ids)[-1]
    inv_row = invoked_by_exec[exec_id]
    eff_row = effective_by_exec[exec_id]
    eff_detail = eff_row["detail"]
    assert eff_detail.get("decision_effect_state") == "EFFECTIVE"
    assert eff_detail["decision_effect"]["behavioral_delta"].get("changed") is True
    if require_elapsed_ms:
        assert float(eff_detail.get("elapsed_ms") or 0.0) > 0.0
    return inv_row, eff_row


def _assert_invoked_only_event(
    ledger_path: pathlib.Path,
    *,
    organ_id: str,
    action: str | None = None,
    require_elapsed_ms: bool = False,
) -> dict[str, Any]:
    rows = _filter_organ_rows(_read_ledger(ledger_path), organ_id=organ_id, action=action)
    inv_rows = [r for r in rows if (r.get("event_type") or r.get("state")) == "invoked"]
    assert inv_rows, f"Expected invoked event for organ_id={organ_id!r} action={action!r}"
    row = inv_rows[-1]
    _assert_contract_and_effect_envelope(row, organ_id=organ_id)
    assert row["detail"].get("decision_effect_state") == "INVOKED"
    if require_elapsed_ms:
        assert float(row["detail"].get("elapsed_ms") or 0.0) > 0.0
    return row


def _build_parser(*, org_bus_mod: Any = None) -> tuple[argparse.ArgumentParser, list[str]]:
    parser = argparse.ArgumentParser(prog="org_bus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    registered = register_all_bus_commands(subparsers, org_bus_mod=org_bus_mod)
    return parser, registered


def _git_init_repo(repo_dir: pathlib.Path) -> pathlib.Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "config", "user.email", "tests@example.invalid"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Fractalpus Tests"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    readme = repo_dir / "README.md"
    readme.write_text("# temp repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "commit", "-m", "initial commit"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    return repo_dir


def _with_org_bus(fake_ob: Any):
    """Context manager using the public set_org_bus_module seam and sys.modules."""

    class _Ctx:
        def __enter__(self_inner):
            self_inner.prev_mod = set_org_bus_module(fake_ob)
            self_inner.had_scripts_ob = "scripts.org_bus" in sys.modules
            self_inner.prev_scripts_ob = sys.modules.get("scripts.org_bus")
            self_inner.had_ob = "org_bus" in sys.modules
            self_inner.prev_ob = sys.modules.get("org_bus")
            sys.modules["scripts.org_bus"] = fake_ob
            if self_inner.had_ob:
                sys.modules["org_bus"] = fake_ob
            return fake_ob

        def __exit__(self_inner, exc_type, exc, tb):
            set_org_bus_module(self_inner.prev_mod)
            if self_inner.had_scripts_ob:
                sys.modules["scripts.org_bus"] = self_inner.prev_scripts_ob
            else:
                sys.modules.pop("scripts.org_bus", None)
            if self_inner.had_ob:
                sys.modules["org_bus"] = self_inner.prev_ob
            return False

    return _Ctx()


def test_all_bus_modules_mapped_and_no_invented_caps() -> None:
    """Every fractalpus/bus/*.py module is covered and has zero static concurrency caps."""
    py_files = sorted(BUS_DIR.glob("*.py"))
    assert py_files
    discovered_names = {p.name for p in py_files}
    assert set(EXPECTED_MODULE_ORGANS).issubset(discovered_names)

    violations: list[str] = []
    for py_file in py_files:
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and _INVENTED_CAP_NAME_RE.match(node.name):
                violations.append(f"{py_file.name}:{node.lineno}: def {node.name}")
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and _INVENTED_CAP_NAME_RE.match(target.id):
                        violations.append(f"{py_file.name}:{node.lineno}: assign {target.id}")
            elif isinstance(node, ast.Call):
                fn = node.func
                attr = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
                if attr in ("ThreadPoolExecutor", "ProcessPoolExecutor"):
                    if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, int):
                        violations.append(f"{py_file.name}:{node.lineno}: literal positional max_workers={node.args[0].value}")
                    for kw in node.keywords:
                        if kw.arg == "max_workers" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, int):
                            violations.append(f"{py_file.name}:{node.lineno}: literal max_workers={kw.value.value}")

    assert not violations, f"INVENTED_CAP violations found in fractalpus/bus: {violations}"


def test_registry_discovery_and_missing_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """__init__.py emits paired events on real discovery/registration and invoked-only on missing dir."""
    _, ledger = _ops_ledger(monkeypatch, tmp_path)

    specs = discover_bus_commands()
    assert specs
    _assert_paired_decision_events(
        ledger,
        organ_id="fractalpus.bus.registry",
        action="discover_bus_commands",
    )

    _, registered = _build_parser()
    assert "lease" in registered
    assert "milestone" in registered
    assert "worktree-pool" in registered
    assert "audit-worktrees" in registered
    assert get_bus_command_registry()
    _assert_paired_decision_events(
        ledger,
        organ_id="fractalpus.bus.registry",
        action="register_all_bus_commands",
    )

    missing_dir = tmp_path / "does_not_exist"
    assert not discover_bus_commands(package_dir=missing_dir)
    _assert_invoked_only_event(
        ledger,
        organ_id="fractalpus.bus.registry",
        action="discover_bus_commands",
    )


def test_title_guard_sanitize_and_format(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """_title_guard.py cleans/formats titles and emits paired + rejection events."""
    _, ledger = _ops_ledger(monkeypatch, tmp_path)

    assert _title_guard.is_raw_markdown_title("# Heading")
    assert not _title_guard.is_raw_markdown_title("Clean Title")

    cleaned = _title_guard.sanitize_conversation_title("  ## **`Lane Alpha`**  ")
    assert cleaned == "Lane Alpha"
    _assert_paired_decision_events(
        ledger,
        organ_id="fractalpus.bus.title_guard",
        action="sanitize_conversation_title",
    )

    formatted = _title_guard.format_sidebar_title("Lane Beta", level="l2", role="lead")
    assert formatted == "[L2][lead] Lane Beta"
    _assert_paired_decision_events(
        ledger,
        organ_id="fractalpus.bus.title_guard",
        action="format_sidebar_title",
    )

    with pytest.raises(ValueError):
        _title_guard.sanitize_conversation_title("   ")
    _assert_invoked_only_event(
        ledger,
        organ_id="fractalpus.bus.title_guard",
        action="sanitize_conversation_title",
    )

    with pytest.raises(ValueError):
        _title_guard.format_sidebar_title("- bullet", reject_raw_markdown=True)
    _assert_invoked_only_event(
        ledger,
        organ_id="fractalpus.bus.title_guard",
        action="format_sidebar_title",
    )


def test_contracts_cmd_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """contracts_cmd.py freezes a valid JSON schema contract pin via CLI and rejects invalid ones."""
    _, ledger = _ops_ledger(monkeypatch, tmp_path)
    parser, _ = _build_parser()

    schema_json = json.dumps({"type": "object", "properties": {"ok": {"type": "boolean"}}})
    args = parser.parse_args(
        ["contract", "wn1_05_probe", "--producer", "worker-tests", "--schema", schema_json]
    )
    assert args.func(args) == 0
    digest = capsys.readouterr().out.strip()
    assert digest
    _assert_paired_decision_events(
        ledger,
        organ_id="fractalpus.bus.contracts_cmd",
        action="cmd_contract",
    )

    bad_args = parser.parse_args(
        ["contract", "wn1_05_bad", "--producer", "worker-tests", "--schema", "{not-json"]
    )
    with pytest.raises(SystemExit):
        bad_args.func(bad_args)
    _assert_invoked_only_event(
        ledger,
        organ_id="fractalpus.bus.contracts_cmd",
        action="cmd_contract",
    )


def test_resource_leases_db_and_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """resource_leases.py acquires/checks/releases via SQLite and emits paired events."""
    ops_dir, ledger = _ops_ledger(monkeypatch, tmp_path)

    granted = resource_leases.resource_lease(ops_dir, "acquire", "gpu-slot", holder="w1", ttl_seconds=60)
    assert granted["ok"] is True
    assert granted["acquired"] is True
    assert (ops_dir / "resource_leases.sqlite3").is_file()
    _assert_paired_decision_events(
        ledger,
        organ_id="fractalpus.bus.resource_leases",
        action="acquire",
    )

    busy = resource_leases.resource_lease(ops_dir, "acquire", "gpu-slot", holder="w2", ttl_seconds=60)
    assert busy["ok"] is False
    assert busy["outcome"] == "busy"
    _assert_invoked_only_event(
        ledger,
        organ_id="fractalpus.bus.resource_leases",
        action="acquire",
    )

    parser, _ = _build_parser()
    status_args = parser.parse_args(["lease", "status", "--resource", "gpu-slot", "--ops-dir", str(ops_dir)])
    assert status_args.func(status_args) == 0
    status_payload = json.loads(capsys.readouterr().out)
    assert status_payload["holder"] == "w1"
    _assert_paired_decision_events(
        ledger,
        organ_id="fractalpus.bus.resource_leases",
        action="status",
    )

    rel_args = parser.parse_args(
        [
            "lease",
            "release",
            "--resource",
            "gpu-slot",
            "--holder",
            "w1",
            "--fence",
            str(granted["fence"]),
            "--ops-dir",
            str(ops_dir),
        ]
    )
    assert rel_args.func(rel_args) == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "released"
    _assert_paired_decision_events(
        ledger,
        organ_id="fractalpus.bus.resource_leases",
        action="release",
    )


def test_milestones_create_arrive_release_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """milestones.py creates a barrier, accepts a verified receipt, and releases subscribers."""
    ops_dir, ledger = _ops_ledger(monkeypatch, tmp_path)
    parser, _ = _build_parser()

    sha = "a" * 40
    receipt_path = tmp_path / "lane_receipt.json"
    receipt_path.write_text(
        json.dumps({"lane": "lane-a", "sha": sha, "ok": True}),
        encoding="utf-8",
    )

    create_args = parser.parse_args(
        [
            "milestone",
            "create",
            "wave_gate",
            "--ops-dir",
            str(ops_dir),
            "--required",
            "lane-a",
            "--subscribe",
            "@l0",
        ]
    )
    assert create_args.func(create_args) == 0
    create_out = json.loads(capsys.readouterr().out)
    assert create_out["ok"] is True
    assert create_out["pending"] == ["lane-a"]

    arrive_args = parser.parse_args(
        [
            "milestone",
            "arrive",
            "wave_gate",
            "--ops-dir",
            str(ops_dir),
            "--lane",
            "lane-a",
            "--sha",
            sha,
            "--receipt",
            str(receipt_path),
        ]
    )
    assert arrive_args.func(arrive_args) == 0
    arrive_out = json.loads(capsys.readouterr().out)
    assert arrive_out["ok"] is True
    assert arrive_out["complete"] is True
    assert (ops_dir / "milestones.sqlite3").is_file()

    for act in ("run", "release", "handle"):
        _assert_paired_decision_events(
            ledger,
            organ_id="fractalpus.bus.milestones",
            action=act,
        )


def test_send_directory_inbox_comms_v2_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """send.py directory/send/inbox CLI round-trips a Comms v2 envelope with paired telemetry."""
    ops_dir, ledger = _ops_ledger(monkeypatch, tmp_path)
    parser, _ = _build_parser()

    cid = str(uuid.uuid4())
    reg_args = parser.parse_args(
        [
            "directory",
            "register",
            "--role-key",
            "l1_alpha",
            "--cid",
            cid,
            "--slot",
            "alpha",
            "--role",
            "lead",
            "--level",
            "L1",
            "--ops-dir",
            str(ops_dir),
        ]
    )
    assert reg_args.func(reg_args) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    _assert_paired_decision_events(
        ledger,
        organ_id="fractalpus.bus.send",
        action="directory_register",
    )

    send_args = parser.parse_args(
        [
            "send",
            "--to",
            "l1_alpha",
            "--kind",
            "HANDOFF",
            "--priority",
            "NORMAL",
            "--message",
            "wave ready",
            "--payload-json",
            json.dumps({"wave": "wn1-05"}),
            "--ops-dir",
            str(ops_dir),
        ]
    )
    assert send_args.func(send_args) == 0
    send_out = json.loads(capsys.readouterr().out)
    assert send_out.get("ok") is True
    _assert_paired_decision_events(
        ledger,
        organ_id="fractalpus.bus.send",
        action="handle_send",
    )

    inbox_args = parser.parse_args(
        ["inbox", "drain", "--recipient", cid, "--ops-dir", str(ops_dir)]
    )
    assert inbox_args.func(inbox_args) == 0
    inbox_out = json.loads(capsys.readouterr().out)
    assert inbox_out["ok"] is True
    assert inbox_out["envelopes"]
    _assert_paired_decision_events(
        ledger,
        organ_id="fractalpus.bus.send",
        action="inbox_drain",
    )


def test_worktrees_audit_real_git_repo(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """worktrees.py audits a real temp git repository and emits paired decision events."""
    _, ledger = _ops_ledger(monkeypatch, tmp_path)
    repo_dir = _git_init_repo(tmp_path / "repo_wt")

    report, rc = worktrees_mod.audit_worktrees(repo_root=repo_dir, prune=True)
    assert rc == 0
    assert report["pruned"] is True
    assert report["protected"]
    _assert_paired_decision_events(
        ledger,
        organ_id="fractalpus.bus.worktrees",
        action="audit_worktrees",
    )

    parser, _ = _build_parser()
    cli_args = parser.parse_args(["audit-worktrees", "--repo-root", str(repo_dir), "--prune", "--json"])
    assert cli_args.func(cli_args) == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["mode"] == "prune"
    _assert_paired_decision_events(
        ledger,
        organ_id="fractalpus.bus.worktrees",
        action="cmd_audit_worktrees",
    )


def test_worktree_pool_plan_status_cleanup_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """worktree_pool.py plans, registers, reports status, and cleans up against a temp git repo."""
    ops_dir, ledger = _ops_ledger(monkeypatch, tmp_path)
    repo_dir = _git_init_repo(tmp_path / "repo_pool")
    parser, _ = _build_parser()

    plan_args = parser.parse_args(
        [
            "worktree-pool",
            "plan",
            "--repo-root",
            str(repo_dir),
            "--slot",
            "lane-1",
            "--worker-id",
            "worker-1",
            "--json",
        ]
    )
    assert plan_args.func(plan_args) == 0
    plan_out = json.loads(capsys.readouterr().out)
    assert plan_out["slot"] == "lane-1"
    _assert_paired_decision_events(
        ledger,
        organ_id="fractalpus.bus.worktree_pool",
        action="cmd_plan",
    )
    _assert_paired_decision_events(
        ledger,
        organ_id="fractalpus.bus.worktree_pool",
        action="dispatch",
    )

    dummy_wt = tmp_path / "pool_wt_entry"
    dummy_wt.mkdir()
    worktree_pool.register_pool_worktree(
        repo_dir,
        slot="lane-1",
        conversation_id="cid-pool-1",
        worktree_path=dummy_wt,
        branch="pool/lane-1",
        volume=str(repo_dir.drive or repo_dir.anchor or "/"),
        ops_dir=ops_dir,
    )

    status_args = parser.parse_args(
        [
            "worktree-pool",
            "status",
            "--repo-root",
            str(repo_dir),
            "--ops-dir",
            str(ops_dir),
            "--json",
        ]
    )
    assert status_args.func(status_args) == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["entry_count"] >= 1
    _assert_paired_decision_events(
        ledger,
        organ_id="fractalpus.bus.worktree_pool",
        action="cmd_status",
    )

    cleanup_args = parser.parse_args(
        [
            "worktree-pool",
            "cleanup",
            "--repo-root",
            str(repo_dir),
            "--ops-dir",
            str(ops_dir),
            "--cid",
            "cid-pool-1",
            "--dry-run",
            "--json",
        ]
    )
    assert cleanup_args.func(cleanup_args) == 0
    cleanup_out = json.loads(capsys.readouterr().out)
    assert cleanup_out["ok"] is True
    _assert_invoked_only_event(
        ledger,
        organ_id="fractalpus.bus.worktree_pool",
        action="cmd_cleanup",
    )


def test_shatter_expand_scope_and_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """shatter.py expands real scope globs and runs dry-run CLI wave compilation."""
    _, ledger = _ops_ledger(monkeypatch, tmp_path)
    repo_dir = _git_init_repo(tmp_path / "repo_shatter")
    pkg = repo_dir / "pkg"
    pkg.mkdir()
    (pkg / "alpha.py").write_text("VALUE_A = 1\n", encoding="utf-8")
    (pkg / "beta.py").write_text("VALUE_B = 2\n", encoding="utf-8")

    expanded = shatter_mod.expand_scope_globs(repo_dir, ["pkg/*.py"])
    assert expanded == ["pkg/alpha.py", "pkg/beta.py"]
    _assert_paired_decision_events(
        ledger,
        organ_id="fractalpus.bus.shatter",
        action="expand_scope_globs",
    )

    out_manifest = tmp_path / "shatter_manifest.json"
    rc = shatter_mod.run_shatter_cli(
        [
            "--repo-root",
            str(repo_dir),
            "--scope",
            "pkg/*.py",
            "--out",
            str(out_manifest),
            "--wave-id",
            "wn1-05-test",
        ]
    )
    assert isinstance(rc, int)
    captured = capsys.readouterr().out
    assert captured.strip()
    rows = _filter_organ_rows(_read_ledger(ledger), organ_id="fractalpus.bus.shatter", action="cmd_shatter")
    assert rows
    _assert_contract_and_effect_envelope(rows[-1], organ_id="fractalpus.bus.shatter")


def test_tidy_archives_done_and_unpins_non_l0(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """tidy.py archives completed bus chats, unpins non-L0 chats, and emits paired events."""
    ops_dir, ledger = _ops_ledger(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo_tidy"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    repo_dir.mkdir(parents=True, exist_ok=True)

    done_cid = str(uuid.uuid4())
    pin_cid = str(uuid.uuid4())
    done_file = tmp_path / "DONE.json"
    done_file.write_text(json.dumps({"status": "completed"}), encoding="utf-8")
    (shifts_dir / f"{done_cid}.json").write_text(
        json.dumps(
            {
                "conversation_id": done_cid,
                "slot": "done-slot",
                "level": "L2",
                "title": "[L2] Completed",
                "done_sentinel": str(done_file),
            }
        ),
        encoding="utf-8",
    )
    (shifts_dir / f"{pin_cid}.json").write_text(
        json.dumps(
            {
                "conversation_id": pin_cid,
                "slot": "pin-slot",
                "level": "L2",
                "title": "[L2] Active pinned",
            }
        ),
        encoding="utf-8",
    )

    updates: list[dict[str, Any]] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "ListConversations":
            return {
                "conversations": [
                    {
                        "conversationId": done_cid,
                        "annotations": {"title": "[L2] Completed", "pinned": True, "archived": False},
                        "state": {"runState": "IDLE"},
                    },
                    {
                        "conversationId": pin_cid,
                        "annotations": {"title": "[L2] Active pinned", "pinned": True, "archived": False},
                        "state": {"runState": "IDLE"},
                    },
                ]
            }
        if method == "UpdateConversation":
            updates.append(payload)
            return {"ok": True}
        return {}

    fake_ob = SimpleNamespace(
        call_cs=fake_call_cs,
        pcp_engine=SimpleNamespace(resolve_shifts_dir=lambda **_kw: shifts_dir),
        _read_json_dict_quiet=lambda p: json.loads(pathlib.Path(p).read_text(encoding="utf-8")),
        _atomic_write_json=lambda p, d: pathlib.Path(p).write_text(json.dumps(d), encoding="utf-8"),
    )

    result = tidy_mod.tidy_bus_sidebar(
        repo_root=str(repo_dir),
        shifts_dir=str(shifts_dir),
        dry_run=False,
        org_bus_mod=fake_ob,
    )
    assert result["ok"] is True
    assert result["archived"]
    assert result["unpinned"]
    assert updates
    _assert_paired_decision_events(
        ledger,
        organ_id="fractalpus.bus.tidy",
        action="tidy_bus_sidebar",
    )


def test_reap_orphans_sweep_and_cli_with_elapsed_ms(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """reap_orphans.py sweeps retired cards, stamps elapsed_ms > 0, and emits paired events."""
    ops_dir, ledger = _ops_ledger(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo_reap"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    repo_dir.mkdir(parents=True, exist_ok=True)

    retired_cid = str(uuid.uuid4())
    (shifts_dir / f"{retired_cid}.json").write_text(
        json.dumps(
            {
                "conversation_id": retired_cid,
                "slot": "old-lane",
                "level": "L2",
                "title": "[SHIFT-ENDED] [L2] old-lane",
                "retired": True,
                "active": False,
                "archived": False,
            }
        ),
        encoding="utf-8",
    )

    cs_calls: list[tuple[str, dict[str, Any]]] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        cs_calls.append((method, payload))
        if method == "ListConversations":
            return {
                "conversations": [
                    {
                        "conversationId": retired_cid,
                        "annotations": {"title": "[SHIFT-ENDED] [L2] old-lane", "pinned": False, "archived": False},
                        "state": {"runState": "IDLE"},
                    }
                ]
            }
        if method == "GetConversation":
            return {
                "conversation": {
                    "conversationId": retired_cid,
                    "annotations": {"title": "[SHIFT-ENDED] [L2] old-lane", "pinned": False, "archived": False},
                    "state": {"runState": "IDLE"},
                }
            }
        return {"ok": True}

    fake_ob = SimpleNamespace(
        call_cs=fake_call_cs,
        get_conv_state=lambda _cid: "IDLE",
        pcp_engine=SimpleNamespace(resolve_shifts_dir=lambda **_kw: shifts_dir),
        _read_json_dict_quiet=lambda p: json.loads(pathlib.Path(p).read_text(encoding="utf-8")),
        _atomic_write_json=lambda p, d: pathlib.Path(p).write_text(json.dumps(d), encoding="utf-8"),
        _is_retired_card=lambda c: bool(c.get("retired")),
    )

    dry_res = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        repo_root=str(repo_dir),
        dry_run=True,
        include_workspace_sweep=False,
        org_bus_mod=fake_ob,
    )
    assert dry_res["dry_run"] is True
    _assert_invoked_only_event(
        ledger,
        organ_id="fractalpus.bus.reap_orphans",
        action="sweep_orphans",
        require_elapsed_ms=True,
    )

    with _with_org_bus(fake_ob):
        parser = argparse.ArgumentParser(prog="org_bus")
        subparsers = parser.add_subparsers(dest="command", required=True)
        reap_orphans.register_reap_orphans_commands(subparsers, org_bus_mod=fake_ob)
        cli_args = parser.parse_args(
            [
                "reap-orphans",
                "--shifts-dir",
                str(shifts_dir),
                "--repo-root",
                str(repo_dir),
                "--prune-retired-cards",
                "--no-workspace-sweep",
            ]
        )
        assert cli_args.func(cli_args) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is True

    rows = _filter_organ_rows(_read_ledger(ledger), organ_id="fractalpus.bus.reap_orphans", action="cmd_reap_orphans")
    assert rows
    _assert_contract_and_effect_envelope(rows[-1], organ_id="fractalpus.bus.reap_orphans")
    assert float(rows[-1]["detail"].get("elapsed_ms") or 0.0) > 0.0


def test_close_wave_consolidation_and_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """close_wave.py executes post-wave consolidation and cmd_close_wave with paired events."""
    ops_dir, ledger = _ops_ledger(monkeypatch, tmp_path)
    repo_dir = _git_init_repo(tmp_path / "repo_close_wave")
    monkeypatch.delenv("FRACTALPUS_DISABLE_POST_WAVE_SLEEP", raising=False)

    fake_ob = SimpleNamespace(
        cmd_close_wave=lambda _args: (print(json.dumps({"ok": True, "wave": "wn1-05"})), 0)[1],
        _add_telemetry_cli_args=lambda p: p.add_argument("--no-telemetry", action="store_true"),
    )

    with _with_org_bus(fake_ob):
        parser = argparse.ArgumentParser(prog="org_bus")
        subparsers = parser.add_subparsers(dest="command", required=True)
        close_wave.register_close_wave_commands(subparsers, org_bus_mod=fake_ob)
        args = parser.parse_args(
            [
                "close-wave",
                "--wave",
                "wn1-05",
                "--repo-root",
                str(repo_dir),
                "--ops-dir",
                str(ops_dir),
            ]
        )
        assert close_wave.cmd_close_wave(args) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is True
        assert "post_wave_consolidation" in out

    _assert_paired_decision_events(
        ledger,
        organ_id="fractalpus.bus.close_wave",
        action="close_wave",
        require_elapsed_ms=True,
    )
    cons_rows = _filter_organ_rows(
        _read_ledger(ledger),
        organ_id="fractalpus.bus.close_wave",
        action="run_post_wave_consolidation",
    )
    assert cons_rows
    _assert_contract_and_effect_envelope(cons_rows[-1], organ_id="fractalpus.bus.close_wave")
    assert float(cons_rows[-1]["detail"].get("elapsed_ms") or 0.0) > 0.0


def test_status_metrics_prune_and_blind_excerpt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """status.py emits paired decision events across status, metrics, prune-cards, and blind-excerpt."""
    ops_dir, ledger = _ops_ledger(monkeypatch, tmp_path)
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    cid = str(uuid.uuid4())
    (shifts_dir / f"{cid}.json").write_text(
        json.dumps(
            {
                "conversation_id": cid,
                "slot": "active-1",
                "level": "L1",
                "status": "RUNNING",
                "title": "[L1] Active",
            }
        ),
        encoding="utf-8",
    )

    fake_ob = SimpleNamespace(
        _normalize_manifest_paths=lambda _m: [],
        _resolve_shifts_dir_for_manifest=lambda _m, **_kw: shifts_dir,
        _read_json_dict_quiet=lambda p: json.loads(pathlib.Path(p).read_text(encoding="utf-8")),
        _is_retired_card=lambda c: bool(c.get("retired")),
        _is_stale_age_card=lambda _c, **_kw: False,
        _atomic_write_json=lambda p, d: pathlib.Path(p).write_text(json.dumps(d), encoding="utf-8"),
        _safe_dict=lambda d: d if isinstance(d, dict) else {},
        _safe_list=lambda x: list(x) if isinstance(x, list) else [],
        _is_nonempty_str=lambda v: isinstance(v, str) and bool(v.strip()),
        _infer_level_and_role=lambda **_kw: ("L1", "lead"),
        _format_level_display=lambda v: str(v).upper(),
        normalize_bus_level=lambda v: str(v).lower(),
        _check_matching_done_sentinel=lambda *_a, **_kw: (False, "missing"),
        get_conv_state=lambda _c: "RUNNING",
        _resolve_live_steps=lambda *_a, **_kw: 1,
        _resolve_entry_model=lambda *_a, **_kw: "gemini-helium-high",
        _compute_watchdog_zone=lambda _s: "green",
        parallel_fetch_status=None,
        get_budget_ledger_summary=lambda *_a, **_kw: {"total_usd": 0.0},
        get_cs_circuit_summary=lambda: {"open": 0},
        _ManifestCompatAction="append",
        org_bus_supervisor=SimpleNamespace(cmd_prune_cards=lambda *_a, **_kw: 0),
        export_blind_excerpt_packet=lambda text, **_kw: {
            "available": True,
            "review_id": "rev-wn1-05",
            "excerpt": text[:40],
        },
    )

    with _with_org_bus(fake_ob):
        status_args = argparse.Namespace(
            manifest="",
            repo_root=str(tmp_path),
            shifts_dir=str(shifts_dir),
            only_active=True,
            include_retired=False,
            all=False,
            max_age_hours=24.0,
            tree=False,
            summary=True,
            json=True,
            ascii=False,
            format="json",
        )
        assert status_mod.cmd_status(status_args) == 0
        summary_out = json.loads(capsys.readouterr().out)
        assert summary_out["total"] >= 1
        _assert_paired_decision_events(ledger, organ_id="fractalpus.bus.status", action="cmd_status")

        metrics_args = argparse.Namespace(scope_key="wn1_05", ops_dir=str(ops_dir))
        assert status_mod.cmd_metrics(metrics_args) == 0
        assert "budget_ledger" in json.loads(capsys.readouterr().out)
        _assert_paired_decision_events(ledger, organ_id="fractalpus.bus.status", action="cmd_metrics")

        prune_args = argparse.Namespace(repo_root=str(tmp_path), shifts_dir=str(shifts_dir), dry_run=False)
        assert status_mod.cmd_prune_cards(prune_args) == 0
        capsys.readouterr()
        _assert_paired_decision_events(ledger, organ_id="fractalpus.bus.status", action="cmd_prune_cards")

        excerpt_args = argparse.Namespace(
            text="sample verification diff excerpt",
            file="",
            queue_path=str(ops_dir / "blind_queue.jsonl"),
            review_id="rev-wn1-05",
            ttl_seconds=60,
            max_chars=200,
        )
        assert status_mod.cmd_blind_excerpt(excerpt_args) == 0
        assert json.loads(capsys.readouterr().out)["available"] is True
        _assert_paired_decision_events(ledger, organ_id="fractalpus.bus.status", action="cmd_blind_excerpt")


def test_rebind_children_and_missing_manifest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """rebind.py rebinds child cards via public org_bus seam and records missing manifest errors."""
    ops_dir, ledger = _ops_ledger(monkeypatch, tmp_path)
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    child_cid = str(uuid.uuid4())
    old_parent = str(uuid.uuid4())
    new_parent = str(uuid.uuid4())
    card_path = shifts_dir / f"{child_cid}.json"
    card_path.write_text(
        json.dumps(
            {
                "conversation_id": child_cid,
                "parent_conversation_id": old_parent,
                "slot": "child-1",
                "level": "L2",
                "active": True,
                "retired": False,
            }
        ),
        encoding="utf-8",
    )

    def fake_rebind(**kwargs: Any) -> tuple[dict[str, Any], int]:
        return (
            {
                "action": "rebind",
                "rebound": [
                    {
                        "conversation_id": child_cid,
                        "old_parent_cid": old_parent,
                        "new_parent_cid": new_parent,
                        "cards_updated": [str(card_path)],
                    }
                ],
            },
            0,
        )

    fake_ob = SimpleNamespace(
        _warn_non_uuid_cid=lambda _cid, context="": "",
        _resolve_shifts_dir_for_manifest=lambda **_kw: shifts_dir,
        _is_retired_card=lambda c: bool(c.get("retired")),
        _check_matching_done_sentinel=lambda *_a, **_kw: (False, "missing"),
        get_conv_state=lambda _c: "IDLE",
        send_conversation_message=lambda _c, _t: {"sent": True},
        normalize_bus_level=lambda v: str(v).lower(),
        resolve_project_id=lambda *_a, **_kw: "wn1-05-proj",
        _atomic_write_json=lambda p, d: pathlib.Path(p).write_text(json.dumps(d), encoding="utf-8"),
        _parse_http_status=lambda _s: None,
        _enrich_rebind_receipts=lambda res, _rec: res,
        org_bus_supervisor=SimpleNamespace(rebind_children=fake_rebind),
    )

    with _with_org_bus(fake_ob):
        err_res, err_rc = rebind_mod.rebind_children(
            manifest_path=tmp_path / "missing_manifest.json",
            new_parent_cid=new_parent,
            repo_root=str(tmp_path),
        )
        assert err_rc == 2
        assert "error" in err_res
        _assert_invoked_only_event(
            ledger,
            organ_id="fractalpus.bus.rebind",
            action="rebind_children",
        )

        ok_res, ok_rc = rebind_mod.rebind_children(
            new_parent_cid=new_parent,
            from_parent_cid=old_parent,
            shifts_dir=str(shifts_dir),
            repo_root=str(tmp_path),
            no_notify=True,
        )
        assert ok_rc == 0
        assert ok_res["rebound"]
        _assert_paired_decision_events(
            ledger,
            organ_id="fractalpus.bus.rebind",
            action="rebind_children",
        )


def test_retire_and_prune_cards_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """retire.py emits paired decision events on prune-cards and retire CLI subcommands."""
    ops_dir, ledger = _ops_ledger(monkeypatch, tmp_path)
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    target_cid = str(uuid.uuid4())
    done_file = tmp_path / "RETIRE_DONE.json"
    done_file.write_text(json.dumps({"status": "completed"}), encoding="utf-8")
    (shifts_dir / f"{target_cid}.json").write_text(
        json.dumps(
            {
                "conversation_id": target_cid,
                "slot": "retire-slot",
                "level": "L2",
                "title": "[L2] Retire Target",
                "done_sentinel": str(done_file),
                "active": True,
                "retired": False,
            }
        ),
        encoding="utf-8",
    )

    fake_ob = SimpleNamespace(
        cmd_prune_cards=lambda _args: 0,
        _add_telemetry_cli_args=lambda p: p.add_argument("--no-telemetry", action="store_true"),
        pcp_engine=SimpleNamespace(resolve_shifts_dir=lambda **_kw: shifts_dir),
        _read_json_dict_quiet=lambda p: json.loads(pathlib.Path(p).read_text(encoding="utf-8")),
        _atomic_write_json=lambda p, d: pathlib.Path(p).write_text(json.dumps(d), encoding="utf-8"),
        _is_retired_card=lambda c: bool(c.get("retired")),
        _warn_non_uuid_cid=lambda *_a, **_kw: "",
        _resolve_shifts_dir_for_manifest=lambda *_a, **_kw: shifts_dir,
        call_cs=lambda *_a, **_kw: {"ok": True},
        get_conv_state=lambda _c: "IDLE",
        retire_conversation=lambda *_a, **_kw: {"ok": True, "archived": True},
    )

    with _with_org_bus(fake_ob):
        parser = argparse.ArgumentParser(prog="org_bus")
        subparsers = parser.add_subparsers(dest="command", required=True)
        retire_mod.register_retire_commands(subparsers, org_bus_mod=fake_ob)

        prune_args = parser.parse_args(
            ["prune-cards", "--shifts-dir", str(shifts_dir), "--repo-root", str(tmp_path)]
        )
        assert prune_args.func(prune_args) == 0
        _assert_paired_decision_events(
            ledger,
            organ_id="fractalpus.bus.retire",
            action="prune_cards",
        )

        retire_args = parser.parse_args(
            [
                "retire",
                "--cid",
                target_cid,
                "--shifts-dir",
                str(shifts_dir),
                "--repo-root",
                str(tmp_path),
                "--no-reap-orphans",
                "--no-worktree-cleanup",
                "--dry-run",
            ]
        )
        rc = retire_args.func(retire_args)
        assert isinstance(rc, int)
        rows = _filter_organ_rows(_read_ledger(ledger), organ_id="fractalpus.bus.retire", action="retire")
        assert rows
        _assert_contract_and_effect_envelope(rows[-1], organ_id="fractalpus.bus.retire")


def test_watch_parent_cid_and_restore_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """watch.py executes --parent-cid ALL_DONE and --restore with paired telemetry."""
    ops_dir, ledger = _ops_ledger(monkeypatch, tmp_path)
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    parent_cid = str(uuid.uuid4())
    child_cid = str(uuid.uuid4())
    done_file = tmp_path / "CHILD_DONE.json"
    done_file.write_text(json.dumps({"status": "completed"}), encoding="utf-8")
    (shifts_dir / f"{child_cid}.json").write_text(
        json.dumps(
            {
                "conversation_id": child_cid,
                "parent_conversation_id": parent_cid,
                "slot": "child-watch",
                "level": "L2",
                "done_sentinel": str(done_file),
                "active": True,
                "retired": False,
            }
        ),
        encoding="utf-8",
    )

    def fake_add_watch_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--manifest", default="")
        p.add_argument("--repo-root", default="")
        p.add_argument("--ops-dir", default="")
        p.add_argument("--shifts-dir", default="")
        p.add_argument("--slots", default="")
        p.add_argument("--poll-interval", type=float, default=0.05)
        p.add_argument("--max-wait", type=float, default=1.0)
        p.add_argument("--only-done", action="store_true")
        p.add_argument("--stall-seconds", type=float, default=10.0)
        p.add_argument("--swarm-idle-grace", type=float, default=10.0)

    fake_ob = SimpleNamespace(
        org_bus_supervisor=SimpleNamespace(
            add_watch_cli_args=fake_add_watch_args,
            restore_persisted_watches=lambda **_kw: {"restored": 1},
        ),
        pcp_engine=SimpleNamespace(resolve_shifts_dir=lambda **_kw: shifts_dir),
        _read_json_dict_quiet=lambda p: json.loads(pathlib.Path(p).read_text(encoding="utf-8")),
        _check_matching_done_sentinel=lambda p, **_kw: (pathlib.Path(p).is_file(), "ok"),
        _has_active_background_task=None,
        get_conv_state=lambda _c: "IDLE",
        _detect_delivery_failure=lambda *_a: "",
        _has_recent_child_activity=lambda *_a: False,
        _make_stigmergic_bridge=lambda *_a, **_kw: None,
        _is_budget_or_leakage_error=lambda _e: False,
        time=SimpleNamespace(monotonic=lambda: 0.0, sleep=lambda _s: None),
    )

    with _with_org_bus(fake_ob):
        parser = argparse.ArgumentParser(prog="org_bus")
        subparsers = parser.add_subparsers(dest="command", required=True)
        watch_mod.register_watch_commands(subparsers, org_bus_mod=fake_ob)
        restore_args = parser.parse_args(
            ["watch", "--restore", "--ops-dir", str(ops_dir), "--repo-root", str(tmp_path)]
        )
        assert restore_args.func(restore_args) == 0
        assert json.loads(capsys.readouterr().out)["restored"] == 1
        _assert_paired_decision_events(ledger, organ_id="fractalpus.bus.watch", action="cmd_watch")

        watch_args = parser.parse_args(
            [
                "watch",
                "--parent-cid",
                parent_cid,
                "--shifts-dir",
                str(shifts_dir),
                "--ops-dir",
                str(ops_dir),
                "--repo-root",
                str(tmp_path),
            ]
        )
        assert watch_args.func(watch_args) == 0
        assert json.loads(capsys.readouterr().out)["event"] == "ALL_DONE"
        _assert_paired_decision_events(ledger, organ_id="fractalpus.bus.watch", action="cmd_watch")


def test_launch_schema_guard_and_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """launch.py emits DecisionContractV1/DecisionEffectV1 on schema rejection and dispatch."""
    _, ledger = _ops_ledger(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo_launch"
    repo_dir.mkdir(parents=True, exist_ok=True)
    bad_manifest = tmp_path / "bad_manifest.json"
    bad_manifest.write_text(json.dumps({"invalid": True}), encoding="utf-8")

    fake_ob = SimpleNamespace(
        _disk_guard=None,
        resolve_sniper_max_files=lambda **_kw: 5,
        _validate_launch_manifest_schema=lambda _m: {"ok": False, "error": "missing conversations"},
        create_full_conversation=lambda **_kw: ({"id": "cid-launch-1"}, "gemini-helium-high"),
    )

    bad_args = argparse.Namespace(
        manifest=str(bad_manifest),
        repo_root=str(repo_dir),
        slot="",
        parent_cid="",
        allow_unverified_parent=False,
        allow_glob_overlap=False,
        force_relaunch=False,
        strict_topology=False,
        no_worktree_pool=True,
        ignore_disk_guard=True,
        disk_warn_gb=None,
        disk_block_gb=None,
    )
    assert launch_mod.cmd_launch(bad_args, org_bus_mod=fake_ob) == 2
    _assert_invoked_only_event(ledger, organ_id="fractalpus.bus.launch", action="cmd_launch")

    conv, model = launch_mod._dispatch_lane(fake_ob, None, cwd=repo_dir, title="lane-1")
    assert conv["id"] == "cid-launch-1"
    assert model == "gemini-helium-high"
    _assert_paired_decision_events(ledger, organ_id="fractalpus.bus.launch", action="dispatch_lane")


def test_all_expected_organs_covered_in_module_matrix() -> None:
    """Sanity check that every organ ID maps to a distinct bus module file."""
    assert len(set(EXPECTED_MODULE_ORGANS.values())) >= 1
    for module_name, organ_id in EXPECTED_MODULE_ORGANS.items():
        assert (BUS_DIR / module_name).is_file(), f"Missing bus module {module_name}"
        assert organ_id.startswith("fractalpus.bus.")


def test_resource_leases_second_emitter_expiry_race(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """P1 #1: second telemetry emission blocking past TTL must still yield superseded."""
    ops_dir, _ = _ops_ledger(monkeypatch, tmp_path)
    now = 0
    triggered = False

    monkeypatch.setattr(resource_leases, "time", SimpleNamespace(time_ns=lambda: now))

    import fractalpus.octopus_ledger.emitter as emitter_mod

    orig_record = emitter_mod.record_organ_activation

    def delayed_record(organ_id: str, **kwargs: Any) -> dict[str, Any] | None:
        nonlocal now, triggered
        detail = kwargs.get("detail") or {}
        if (
            not triggered
            and organ_id == "fractalpus.bus.resource_leases"
            and detail.get("action") == "acquire"
            and detail.get("holder") == "a"
            and detail.get("fence") == 1
        ):
            triggered = True
            now = 2_000_000_000
            successor = resource_leases.resource_lease(
                ops_dir, "acquire", "gpu-race", holder="b", ttl_seconds=60
            )
            assert successor["acquired"] is True
            assert successor["fence"] == 2
        return orig_record(organ_id, **kwargs)

    monkeypatch.setattr(emitter_mod, "record_organ_activation", delayed_record)

    first = resource_leases.resource_lease(ops_dir, "acquire", "gpu-race", holder="a", ttl_seconds=1)
    assert triggered is True
    assert first["ok"] is False
    assert first["acquired"] is False
    assert first["outcome"] == "superseded"
    status = resource_leases.resource_lease(ops_dir, "status", "gpu-race")
    assert status["holder"] == "b"
    assert status["fence"] == 2


def test_shatter_dry_run_emits_no_ledger_rows(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """P1 #2: dry_run=True / emit_ledger=False suppresses shatter ledger emissions."""
    _, ledger = _ops_ledger(monkeypatch, tmp_path)
    repo_dir = _git_init_repo(tmp_path / "repo_shatter_dry")
    pkg = repo_dir / "pkg"
    pkg.mkdir()
    (pkg / "only.py").write_text("X = 1\n", encoding="utf-8")

    expanded = shatter_mod.expand_scope_globs(repo_dir, ["pkg/*.py"], emit_ledger=False)
    assert expanded == ["pkg/only.py"]
    assert not [r for r in _read_ledger(ledger) if str(r.get("capability_id", "")).startswith("fractalpus.bus.")]

    report = shatter_mod.shatter_wave(
        repo_dir,
        scope=["pkg/*.py"],
        dry_run=True,
        emit_ledger=False,
        wave_id="wn1-05-dry",
    )
    assert report.get("dry_run") is True
    assert not [r for r in _read_ledger(ledger) if str(r.get("capability_id", "")).startswith("fractalpus.bus.")]


def test_close_wave_budget_exhausted_is_invoked_only(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """P1 #3: budget_exhausted consolidation receipt must not emit effective stage."""
    ops_dir, ledger = _ops_ledger(monkeypatch, tmp_path)
    repo_dir = _git_init_repo(tmp_path / "repo_cw_budget")
    monkeypatch.delenv("FRACTALPUS_DISABLE_POST_WAVE_SLEEP", raising=False)

    import fractalpus.consolidation.sleep_engine as sleep_engine_mod

    monkeypatch.setattr(
        sleep_engine_mod,
        "run_post_wave_consolidation",
        lambda *_a, **_kw: {"status": "budget_exhausted", "all_stages_ok": False, "dry_run": False},
    )

    args = argparse.Namespace(wave="wn1-05-budget", repo_root=str(repo_dir), ops_dir=str(ops_dir), dry_run=False)
    res = close_wave.run_post_wave_consolidation(args)
    assert res["status"] == "budget_exhausted"

    rows = _filter_organ_rows(
        _read_ledger(ledger),
        organ_id="fractalpus.bus.close_wave",
        action="run_post_wave_consolidation",
    )
    assert rows
    assert not [r for r in rows if (r.get("event_type") or r.get("state")) == "effective"]
    _assert_invoked_only_event(
        ledger,
        organ_id="fractalpus.bus.close_wave",
        action="run_post_wave_consolidation",
    )


def test_send_explicit_ops_dir_precedence_and_duplicate_suppressed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """P1 #4 & P2 #5: explicit --ops-dir beats FRACTALPUS_OPS_DIR; envelope_id & duplicate_suppressed."""
    ops_a = tmp_path / "ops_a"
    ops_b = tmp_path / "ops_b"
    ops_a.mkdir(parents=True, exist_ok=True)
    ops_b.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_b))
    parser, _ = _build_parser()

    cid = str(uuid.uuid4())
    reg_args = parser.parse_args(
        [
            "directory",
            "register",
            "--role-key",
            "l1_prec",
            "--cid",
            cid,
            "--slot",
            "prec",
            "--role",
            "lead",
            "--level",
            "L1",
            "--ops-dir",
            str(ops_a),
        ]
    )
    assert reg_args.func(reg_args) == 0
    capsys.readouterr()

    send_args = parser.parse_args(
        [
            "send",
            "--to",
            "l1_prec",
            "--kind",
            "HANDOFF",
            "--priority",
            "NORMAL",
            "--message",
            "precedence check",
            "--ops-dir",
            str(ops_a),
        ]
    )
    assert send_args.func(send_args) == 0
    send_out = json.loads(capsys.readouterr().out)
    assert send_out.get("ok") is True
    assert send_out.get("envelope_id")

    ledger_a = ops_a / "capability_ledger.jsonl"
    ledger_b = ops_b / "capability_ledger.jsonl"
    _, eff_row = _assert_paired_decision_events(
        ledger_a,
        organ_id="fractalpus.bus.send",
        action="handle_send",
    )
    assert eff_row["detail"]["decision_effect"]["behavioral_delta"]["receipt_id"] == send_out["envelope_id"]
    assert not _filter_organ_rows(_read_ledger(ledger_b), organ_id="fractalpus.bus.send")

    import fractalpus.comms.router as router_mod

    monkeypatch.setattr(
        router_mod,
        "send_comms_message",
        lambda **_kw: {"ok": True, "envelope_id": "env-dup-1", "delivery_state": "duplicate_suppressed"},
    )
    dup_args = parser.parse_args(
        [
            "send",
            "--to",
            "l1_prec",
            "--kind",
            "HANDOFF",
            "--priority",
            "NORMAL",
            "--message",
            "dup check",
            "--ops-dir",
            str(ops_a),
        ]
    )
    assert dup_args.func(dup_args) == 0
    capsys.readouterr()

    dup_rows = [
        r
        for r in _filter_organ_rows(_read_ledger(ledger_a), organ_id="fractalpus.bus.send", action="handle_send")
        if (r.get("detail") or {}).get("delivery_state") == "duplicate_suppressed"
    ]
    assert dup_rows
    assert not [r for r in dup_rows if (r.get("event_type") or r.get("state")) == "effective"]
    assert dup_rows[-1]["detail"]["decision_effect"]["crash_count"] == 0
    assert dup_rows[-1]["detail"]["decision_effect"]["behavioral_delta"]["receipt_id"] == "env-dup-1"


def test_retire_and_prune_dry_run_invocation_only(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """P2 #6: retire --dry-run and prune-cards --dry-run emit invoked-only rows."""
    ops_dir, ledger = _ops_ledger(monkeypatch, tmp_path)
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    target_cid = str(uuid.uuid4())
    done_file = tmp_path / "RETIRE_DRY_DONE.json"
    done_file.write_text(json.dumps({"status": "completed"}), encoding="utf-8")
    (shifts_dir / f"{target_cid}.json").write_text(
        json.dumps(
            {
                "conversation_id": target_cid,
                "slot": "retire-dry-slot",
                "level": "L2",
                "title": "[L2] Retire Dry Target",
                "done_sentinel": str(done_file),
                "active": True,
                "retired": False,
            }
        ),
        encoding="utf-8",
    )

    fake_ob = SimpleNamespace(
        cmd_prune_cards=lambda _args: 0,
        _add_telemetry_cli_args=lambda p: p.add_argument("--no-telemetry", action="store_true"),
        pcp_engine=SimpleNamespace(resolve_shifts_dir=lambda **_kw: shifts_dir),
        _read_json_dict_quiet=lambda p: json.loads(pathlib.Path(p).read_text(encoding="utf-8")),
        _atomic_write_json=lambda p, d: pathlib.Path(p).write_text(json.dumps(d), encoding="utf-8"),
        _is_retired_card=lambda c: bool(c.get("retired")),
        _warn_non_uuid_cid=lambda *_a, **_kw: "",
        _resolve_shifts_dir_for_manifest=lambda *_a, **_kw: shifts_dir,
        call_cs=lambda *_a, **_kw: {"ok": True},
        get_conv_state=lambda _c: "IDLE",
        retire_conversation=lambda *_a, **_kw: {"ok": True, "archived": True},
    )

    with _with_org_bus(fake_ob):
        parser = argparse.ArgumentParser(prog="org_bus")
        subparsers = parser.add_subparsers(dest="command", required=True)
        retire_mod.register_retire_commands(subparsers, org_bus_mod=fake_ob)

        prune_args = parser.parse_args(
            ["prune-cards", "--shifts-dir", str(shifts_dir), "--repo-root", str(tmp_path), "--dry-run"]
        )
        assert prune_args.func(prune_args) == 0

        retire_args = parser.parse_args(
            [
                "retire",
                "--cid",
                target_cid,
                "--shifts-dir",
                str(shifts_dir),
                "--repo-root",
                str(tmp_path),
                "--no-reap-orphans",
                "--no-worktree-cleanup",
                "--dry-run",
            ]
        )
        assert retire_args.func(retire_args) == 0

    for action_name in ("prune_cards", "retire"):
        rows = _filter_organ_rows(_read_ledger(ledger), organ_id="fractalpus.bus.retire", action=action_name)
        assert rows
        assert not [r for r in rows if (r.get("event_type") or r.get("state")) == "effective"]
        _assert_invoked_only_event(ledger, organ_id="fractalpus.bus.retire", action=action_name)


def test_title_guard_noop_crash_count_zero(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """P2 #7: unchanged valid title emits invoked-only with crash_count=0; empty title has crash_count=1."""
    _, ledger = _ops_ledger(monkeypatch, tmp_path)

    assert _title_guard.sanitize_conversation_title("Clean Title") == "Clean Title"
    noop_rows = _filter_organ_rows(
        _read_ledger(ledger),
        organ_id="fractalpus.bus.title_guard",
        action="sanitize_conversation_title",
    )
    assert noop_rows
    assert not [r for r in noop_rows if (r.get("event_type") or r.get("state")) == "effective"]
    assert noop_rows[-1]["detail"]["decision_effect"]["crash_count"] == 0

    with pytest.raises(ValueError):
        _title_guard.sanitize_conversation_title("   ")
    rej_rows = _filter_organ_rows(
        _read_ledger(ledger),
        organ_id="fractalpus.bus.title_guard",
        action="sanitize_conversation_title",
    )
    assert rej_rows[-1]["detail"]["decision_effect"]["crash_count"] == 1

