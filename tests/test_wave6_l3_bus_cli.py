"""Live E2E tests for Wave 6B L3 board labels, CLI model tiers, and doctor checks (Issue #85)."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import gh_board  # noqa: E402

_HEX_COLOR_RE = re.compile(r"^[0-9A-Fa-f]{6}$")


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent machine-local user configs and ambient env vars from leaking into tests."""
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "nonexistent_user_config.json"))
    monkeypatch.setenv("FRACTALPUS_ROOT", str(REPO_ROOT))
    monkeypatch.setenv("PLUGIN_ROOT", str(REPO_ROOT))
    for var in (
        "FRACTALPUS_CONFIG",
        "FRACTALPUS_GITHUB_REPO",
        "FRACTALPUS_MODEL_L0",
        "FRACTALPUS_MODEL_L1",
        "FRACTALPUS_MODEL_L2",
        "FRACTALPUS_MODEL_L3",
        "FRACTALPUS_MODEL_L3_SUBAGENT",
        "FRACTALPUS_MODEL_WORKER",
        "FRACTALPUS_MODEL_SUBAGENT",
        "FRACTALPUS_MODEL_PEER_SNIPER",
        "FRACTALPUS_BANNED_MODELS",
        "FRACTALPUS_LEVEL",
        "PCP_LEVEL",
    ):
        monkeypatch.delenv(var, raising=False)


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["FRACTALPUS_ROOT"] = str(REPO_ROOT)
    env["PLUGIN_ROOT"] = str(REPO_ROOT)
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPTS_DIR / "fractalpus_cli.py"), *args],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _init_repo(repo: Path) -> Path:
    proc = _run_cli("init", str(repo))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return repo / ".ops" / "fractalpus.json"


# ---------------------------------------------------------------------------
# gh_board.py: level:L3 label taxonomy, self-test, plan & close label helpers
# ---------------------------------------------------------------------------


def test_gh_board_standard_labels_includes_level_l3() -> None:
    names = [name for name, _, _ in gh_board.STANDARD_LABELS]
    assert "level:L2" in names
    assert "level:L3" in names
    assert names.index("level:L3") == names.index("level:L2") + 1

    meta = {name: (color, desc) for name, color, desc in gh_board.STANDARD_LABELS}
    color, desc = meta["level:L3"]
    assert color == "0E8A16"
    assert _HEX_COLOR_RE.match(color), f"Invalid hex color: {color!r}"
    assert isinstance(desc, str) and desc.strip()


def test_gh_board_self_test_and_cli_board_passthrough() -> None:
    direct = subprocess.run(
        [sys.executable, "-B", str(SCRIPTS_DIR / "gh_board.py"), "--self-test"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert direct.returncode == 0, direct.stdout + direct.stderr
    assert "PASS:" in direct.stdout
    assert "level:L3" in direct.stdout

    via_cli = _run_cli("board", "--self-test")
    assert via_cli.returncode == 0, via_cli.stdout + via_cli.stderr
    assert "PASS:" in via_cli.stdout


def test_gh_board_collect_plan_and_close_labels_handle_level_l3() -> None:
    plan = {
        "epics": [
            {
                "key": "ep-l3",
                "title": "L3 Epic",
                "labels": ["type:epic", "level:L1"],
                "status": "in-progress",
                "sub_issues": [
                    {
                        "key": "sub-l3",
                        "title": "Mode A Worker",
                        "labels": ["type:feature,level:L3"],
                        "status": "ready",
                    }
                ],
            }
        ],
        "standalone_issues": [
            {
                "key": "solo-l3",
                "title": "Solo L3 Task",
                "labels": ["type:bug", "level:L3"],
            }
        ],
    }
    required = gh_board.collect_plan_labels(plan)
    assert "level:L3" in required
    assert required == sorted(required)

    removed = gh_board.compute_close_label_removals(
        ["type:feature", "level:L3", "status:in-review", "status:blocked"]
    )
    assert removed == ["status:in-review", "status:blocked"]


# ---------------------------------------------------------------------------
# fractalpus_cli.py: models set/show for L3 & banned-model enforcement
# ---------------------------------------------------------------------------


def test_cli_models_set_and_show_l3_tiers(tmp_path: Path) -> None:
    repo = tmp_path / "l3_models_repo"
    cfg_path = _init_repo(repo)

    # Pre-6A config (no explicit l3 keys) still resolves safe fallbacks in models show
    show_pre = _run_cli("models", "show", "--repo", str(repo), "--json")
    assert show_pre.returncode == 0, show_pre.stdout + show_pre.stderr
    pre_payload = json.loads(show_pre.stdout)
    assert pre_payload["models"]["l3"]
    assert pre_payload["models"]["l3_subagent"]

    # Set explicit L3 and L3 subagent tiers
    set_proc = _run_cli(
        "models",
        "set",
        "--repo",
        str(repo),
        "--l3",
        "gemini-helium-medium",
        "--l3-subagent",
        "gemini-helium-low",
    )
    assert set_proc.returncode == 0, set_proc.stdout + set_proc.stderr

    written = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert written["models"]["l3"] == "gemini-helium-medium"
    assert written["models"]["l3_subagent"] == "gemini-helium-low"

    # JSON show reflects explicit values
    show_json = _run_cli("models", "show", "--repo", str(repo), "--json")
    assert show_json.returncode == 0, show_json.stdout + show_json.stderr
    payload = json.loads(show_json.stdout)
    assert payload["models"]["l3"] == "gemini-helium-medium"
    assert payload["models"]["l3_subagent"] == "gemini-helium-low"

    # Human show also prints both tiers
    show_txt = _run_cli("models", "show", "--repo", str(repo))
    assert show_txt.returncode == 0, show_txt.stdout + show_txt.stderr
    assert "l3" in show_txt.stdout and "gemini-helium-medium" in show_txt.stdout
    assert "l3_subagent" in show_txt.stdout and "gemini-helium-low" in show_txt.stdout


@pytest.mark.parametrize(
    "flag,bad_model",
    [
        ("--l3", "gemini-carbon-medium"),
        ("--l3", "gemini-4-carbon-high"),
        ("--l3", "claude-opus-4"),
        ("--l3-subagent", "gemini-flash-lite"),
        ("--l3-subagent", "neon-xhigh"),
        ("--l3", "   "),
    ],
)
def test_cli_models_set_rejects_banned_or_empty_l3_models(
    tmp_path: Path, flag: str, bad_model: str
) -> None:
    repo = tmp_path / "ban_repo"
    cfg_path = _init_repo(repo)
    before = cfg_path.read_text(encoding="utf-8")

    proc = _run_cli("models", "set", "--repo", str(repo), flag, bad_model)
    assert proc.returncode != 0, f"Expected failure for {flag} {bad_model!r}: {proc.stdout}"
    assert "error:" in proc.stderr.lower()
    # Config must remain untouched on validation failure
    assert cfg_path.read_text(encoding="utf-8") == before


def test_cli_models_set_enforces_same_command_ban_and_sparse_config_defaults(tmp_path: Path) -> None:
    repo = tmp_path / "same_cmd_ban_repo"
    cfg_path = _init_repo(repo)
    before = cfg_path.read_text(encoding="utf-8")

    proc = _run_cli(
        "models",
        "set",
        "--repo",
        str(repo),
        "--ban",
        "forbidden-tier",
        "--l3",
        "forbidden-tier-v2",
    )
    assert proc.returncode != 0
    assert "forbidden-tier" in proc.stderr
    assert cfg_path.read_text(encoding="utf-8") == before

    # Sparse explicit config without banned_models still enforces plugin defaults
    sparse_cfg = tmp_path / "sparse.json"
    sparse_cfg.write_text(json.dumps({"models": {"l2": "gemini-helium-high"}}), encoding="utf-8")
    sparse_proc = _run_cli(
        "models",
        "set",
        "--config",
        str(sparse_cfg),
        "--l3",
        "gemini-carbon-low",
    )
    assert sparse_proc.returncode != 0
    assert "carbon" in sparse_proc.stderr.lower()
    assert "l3" not in json.loads(sparse_cfg.read_text(encoding="utf-8"))["models"]


# ---------------------------------------------------------------------------
# fractalpus_cli.py: doctor L3 models & topology budget checks
# ---------------------------------------------------------------------------


def test_cli_doctor_passes_on_default_pre_6a_repo(tmp_path: Path) -> None:
    repo = tmp_path / "pre6a_repo"
    _init_repo(repo)

    proc = _run_cli("doctor", "--repo", str(repo), "--json")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    by_name = {c["name"]: c for c in data["checks"]}
    assert by_name["topology_config"]["status"] == "PASS", by_name["topology_config"]
    assert by_name["l3_models"]["status"] == "PASS", by_name["l3_models"]
    assert "fallback" in by_name["l3_models"]["detail"] or "l3=" in by_name["l3_models"]["detail"]

    human = _run_cli("doctor", "--repo", str(repo))
    assert human.returncode == 0, human.stdout + human.stderr
    assert "l3_models" in human.stdout
    assert "Result: OK" in human.stdout


@pytest.mark.parametrize("enforce_mode", ["off", "nudge", "strict"])
def test_cli_doctor_passes_with_full_l3_config(tmp_path: Path, enforce_mode: str) -> None:
    repo = tmp_path / f"full_l3_{enforce_mode}"
    cfg_path = _init_repo(repo)
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["models"]["l3"] = "gemini-helium-medium"
    cfg["models"]["l3_subagent"] = "gemini-helium-low"
    cfg["topology"]["max_parallel_l3_per_l2"] = 4
    cfg["topology"]["max_subagents_per_l3"] = 3
    cfg["topology"]["l2_direct_edit_soft_limit"] = 5
    cfg["topology"]["l2_enforce_mode"] = enforce_mode
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    proc = _run_cli("doctor", "--repo", str(repo), "--json")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    by_name = {c["name"]: c for c in data["checks"]}
    assert by_name["topology_config"]["status"] == "PASS"
    assert "max_parallel_l3_per_l2=4" in by_name["topology_config"]["detail"]
    assert "max_subagents_per_l3=3" in by_name["topology_config"]["detail"]
    assert "l2_direct_edit_soft_limit=5" in by_name["topology_config"]["detail"]
    assert f"l2_enforce_mode={enforce_mode}" in by_name["topology_config"]["detail"]
    assert by_name["l3_models"]["status"] == "PASS"
    assert "l3=gemini-helium-medium" in by_name["l3_models"]["detail"]
    assert "l3_subagent=gemini-helium-low" in by_name["l3_models"]["detail"]


@pytest.mark.parametrize(
    "section,key,bad_value,expected_check",
    [
        ("models", "l3", "gemini-carbon-medium", "l3_models"),
        ("models", "l3", "gemini-4-carbon-high", "l3_models"),
        ("models", "l3", "", "l3_models"),
        ("models", "l3_subagent", "claude-sonnet-4", "l3_models"),
        ("models", "l3_subagent", 123, "l3_models"),
        ("topology", "max_parallel_l3_per_l2", 0, "topology_config"),
        ("topology", "max_parallel_l3_per_l2", -1, "topology_config"),
        ("topology", "max_parallel_l3_per_l2", True, "topology_config"),
        ("topology", "max_subagents_per_l3", 0, "topology_config"),
        ("topology", "max_subagents_per_l3", -2, "topology_config"),
        ("topology", "l2_direct_edit_soft_limit", -1, "topology_config"),
        ("topology", "l2_enforce_mode", "invalid-mode", "topology_config"),
        ("topology", "l2_enforce_mode", 42, "topology_config"),
    ],
)
def test_cli_doctor_fails_on_invalid_l3_models_or_topology(
    tmp_path: Path,
    section: str,
    key: str,
    bad_value: object,
    expected_check: str,
) -> None:
    repo = tmp_path / "invalid_l3_repo"
    cfg_path = _init_repo(repo)
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg[section][key] = bad_value
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    proc = _run_cli("doctor", "--repo", str(repo), "--json")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is False
    by_name = {c["name"]: c for c in data["checks"]}
    assert by_name[expected_check]["status"] == "FAIL", by_name[expected_check]
    assert key in by_name[expected_check]["detail"]

    human = _run_cli("doctor", "--repo", str(repo))
    assert human.returncode == 1
    assert "Result: FAIL" in human.stdout


# ---------------------------------------------------------------------------
# Wave 7D Bucket C & Field UX regression tests (Issue #117, Epic #114)
# ---------------------------------------------------------------------------

import concurrent.futures  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402

import org_bus  # noqa: E402


def _make_launch_args(
    *,
    slot: str,
    title: str,
    level: str,
    role: str,
    brief_file: Path,
    out_dir: Path,
    shifts_dir: Path,
    repo_root: Path,
    registry_json: Path,
    parent_cid: str = "cid-parent-001",
    epic: str = "114",
    issue: str = "117",
    parent_issue: str = "",
    no_gh_issue: bool = False,
) -> object:
    import argparse

    return argparse.Namespace(
        slot=slot,
        title=title,
        level=level,
        role=role,
        model="",
        tags=f"wave7d,{level.lower()}",
        brief_file=str(brief_file),
        output_dir=str(out_dir),
        shifts_dir=str(shifts_dir),
        repo_root=str(repo_root),
        registry_json=str(registry_json),
        project_id="proj-test",
        parent_cid=parent_cid,
        child_manifest="",
        handoff_file="",
        epic=epic,
        issue=issue,
        parent_issue=parent_issue,
        no_gh_issue=no_gh_issue,
        custom_layer=[],
        pcp_pin=[],
        owned_glob=[],
        sniper_files=[],
        allow_glob_overlap=False,
        allow_l0_model=False,
        allow_peer_takeover=False,
        auto_role_layer=False,
        pcp_level="",
        pcp_role="",
        model_override="",
    )


def _write_basic_done(
    path: Path,
    *,
    slot: str,
    cid: str,
    deliv: Path,
    extra: dict | None = None,
) -> Path:
    deliv.write_text("# Deliverable\nVerified.\n", encoding="utf-8")
    payload = {
        "slot": slot,
        "conversation_id": cid,
        "status": "complete",
        "completed_utc": "2026-12-19T05:00:00Z",
        "deliverable_path": str(deliv),
    }
    if extra:
        payload.update(extra)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _recent_utc(hours_ago: float = 0.5) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_card(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


# --- 1. Card hygiene: model metadata, identity mismatch, fractalpus board text ---


def test_w7d_launch_one_and_launch_persist_model_and_parent_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import argparse

    repo = tmp_path / "repo"
    repo.mkdir()
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    brief = tmp_path / "brief.md"
    brief.write_text("Execute task.\n", encoding="utf-8")

    monkeypatch.setattr(org_bus, "resolve_project_id", lambda *a, **kw: "proj-test")
    monkeypatch.setattr(org_bus, "_enforce_gh_issue_binding", lambda **kw: None)
    monkeypatch.setattr(org_bus, "_enforce_peer_swarm_fairness", lambda **kw: None)
    monkeypatch.setattr(org_bus, "route_model_for_role", lambda *a, **kw: "requested-tier-model")
    monkeypatch.setattr(
        org_bus,
        "create_full_conversation",
        lambda **kw: ({"id": f"cid-{kw['title']}", "state": {"runState": "RUNNING"}}, "used-effective-model"),
    )

    # cmd_launch_one
    out_one = tmp_path / "out_one"
    reg_one = tmp_path / "reg_one.json"
    args_one = _make_launch_args(
        slot="slot_one",
        title="slot_one_title",
        level="L2",
        role="builder",
        brief_file=brief,
        out_dir=out_one,
        shifts_dir=shifts_dir,
        repo_root=repo,
        registry_json=reg_one,
        parent_cid="cid-parent-one",
    )
    assert org_bus.cmd_launch_one(args_one) == 0

    card_one = json.loads((out_one / "pcp_card.json").read_text(encoding="utf-8"))
    for key, expected in (
        ("model", "used-effective-model"),
        ("requested_model", "requested-tier-model"),
        ("effective_model_arg", "used-effective-model"),
        ("parent_conversation_id", "cid-parent-one"),
    ):
        assert card_one[key] == expected, (key, card_one)
    assert card_one.get("launch_utc")

    reg_data = json.loads(reg_one.read_text(encoding="utf-8"))
    rec_one = reg_data["conversations"][0]
    assert rec_one["model"] == "used-effective-model"
    assert rec_one["requested_model"] == "requested-tier-model"
    assert rec_one["effective_model_arg"] == "used-effective-model"
    assert rec_one["launch_utc"] == card_one["launch_utc"]
    assert rec_one["parent_conversation_id"] == "cid-parent-one"

    # cmd_launch
    out_batch = tmp_path / "out_batch"
    spec_path = tmp_path / "manifest.json"
    spec_path.write_text(
        json.dumps(
            {
                "project_id": "proj-test",
                "parent_conversation_id": "cid-parent-batch",
                "conversations": [
                    {
                        "slot": "slot_batch",
                        "title": "slot_batch_title",
                        "level": "L2",
                        "role": "builder",
                        "brief_path": str(brief),
                        "output_dir": str(out_batch),
                        "epic_issue": "114",
                        "ticket_issue": "117",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    args_batch = argparse.Namespace(
        manifest=str(spec_path),
        repo_root=str(repo),
        shifts_dir=str(shifts_dir),
        project_id="proj-test",
        parent_cid="",
        slot="",
        force_relaunch=False,
        no_gh_issue=False,
        only="",
        skip_existing=False,
        allow_l0_model=False,
        allow_glob_overlap=False,
        allow_peer_takeover=False,
        auto_role_layer=False,
        dry_run=False,
    )
    assert org_bus.cmd_launch(args_batch) == 0

    card_batch = json.loads((out_batch / "pcp_card.json").read_text(encoding="utf-8"))
    assert card_batch["model"] == "used-effective-model"
    assert card_batch["requested_model"] == "requested-tier-model"
    assert card_batch["effective_model_arg"] == "used-effective-model"
    assert card_batch["launch_utc"]
    assert card_batch["parent_conversation_id"] == "cid-parent-batch"

    manifest_after = json.loads(spec_path.read_text(encoding="utf-8"))
    entry = manifest_after["conversations"][0]
    assert entry["effective_model_arg"] == "used-effective-model"
    assert entry["launch_utc"] == card_batch["launch_utc"]
    assert entry["parent_conversation_id"] == "cid-parent-batch"


def test_w7d_validate_json_packet_rejects_card_cid_and_slot_mismatch(tmp_path: Path) -> None:
    _write_card(
        tmp_path / "pcp_card.json",
        {
            "conversation_id": "cid-real",
            "slot": "real_slot",
            "no_gh_issue": True,
        },
    )
    done_path = _write_basic_done(
        tmp_path / "DONE.json",
        slot="wrong_slot",
        cid="cid-wrong",
        deliv=tmp_path / "deliverable.md",
    )
    errs = org_bus.validate_json_packet(done_path, "done")
    assert any("conversation_id_mismatch" in e and "source=pcp_card" in e for e in errs), errs
    assert any("slot_mismatch" in e and "source=pcp_card" in e for e in errs), errs


def test_w7d_gh_board_error_messages_say_fractalpus_board(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        org_bus.config_loader,
        "resolve_github",
        lambda **kw: {"repo": "owner/repo", "enforce_issue_binding": True},
    )
    with pytest.raises(ValueError) as exc1:
        org_bus._enforce_gh_issue_binding(
            slot="l2_demo", level="L2", epic_issue="", ticket_issue="", cwd=tmp_path
        )
    assert "fractalpus board" in str(exc1.value)
    assert "gh_board.py" not in str(exc1.value)

    with pytest.raises(ValueError) as exc2:
        org_bus.check_peer_swarm_fairness_from_issues(
            slot="l2_demo",
            level="L2",
            ticket_issue="1",
            peer_swarms=[{"name": "peerA", "owner_label": "owner:peerA", "min_ready_feature_tickets": 2}],
            open_issues=[],
        )
    assert "fractalpus board" in str(exc2.value)
    assert "gh_board.py" not in str(exc2.value)

    # missing_gh_issue_sync in validate_json_packet
    _write_card(
        tmp_path / "pcp_card.json",
        {
            "conversation_id": "cid-sync",
            "slot": "sync_slot",
            "ticket_issue": "117",
            "epic_issue": "114",
        },
    )
    done_path = _write_basic_done(
        tmp_path / "DONE.json",
        slot="sync_slot",
        cid="cid-sync",
        deliv=tmp_path / "deliverable.md",
    )
    errs = org_bus.validate_json_packet(done_path, "done")
    sync_errs = [e for e in errs if "missing_gh_issue_sync" in e]
    assert sync_errs, errs
    assert "fractalpus board" in sync_errs[0]
    assert "gh_board.py" not in sync_errs[0]


# --- 2. Astra P1-C1: audit_worktrees hard-fails on missing/invalid manifest with apply=True ---


@pytest.mark.parametrize("kind", ["missing", "invalid_json"])
def test_w7d_p1_c1_audit_worktrees_apply_fails_closed_on_bad_manifest(
    tmp_path: Path, kind: str
) -> None:
    if kind == "missing":
        manifest = str(tmp_path / "does_not_exist.json")
    else:
        bad = tmp_path / "broken.json"
        bad.write_text("{not valid json", encoding="utf-8")
        manifest = str(bad)

    calls: list[list[str]] = []

    def fake_runner(cmd: list[str], **kw):
        calls.append(cmd)
        return 0, "", ""

    report, rc = org_bus.audit_worktrees(
        repo_root=tmp_path,
        apply=True,
        manifest=manifest,
        run_cmd=fake_runner,
    )
    assert rc == 2
    assert "error" in report and report["error"]
    assert not any("remove" in c for c in calls), calls


# --- 3. Astra P1-C2: refs/heads/* normalization in classify_worktrees & _extract_active_from_manifest ---


def test_w7d_p1_c2_worktree_branch_ref_normalization(tmp_path: Path) -> None:
    main_wt = tmp_path / "main"
    active_wt = tmp_path / "active_wt"
    main_wt.mkdir()
    active_wt.mkdir()

    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "conversations": [
                    {
                        "slot": "l2_a",
                        "status": "launched",
                        "branch": "refs/heads/feat/wave7d-test",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    active_branches, active_paths = org_bus._extract_active_from_manifest(str(manifest), strict=True)
    assert "feat/wave7d-test" in active_branches

    report = org_bus.classify_worktrees(
        [
            {"path": str(main_wt), "branch": "refs/heads/main"},
            {"path": str(active_wt), "branch": "refs/heads/feat/wave7d-test"},
        ],
        main_repo_root=main_wt,
        active_branches=active_branches,
        active_paths=active_paths,
        has_manifest=True,
    )
    assert len(report["active"]) == 1
    assert report["active"][0]["reason"] == "active_branch"
    assert report["stale"] == []


# --- 4. Astra P1-C3: concurrent manifest RMW loses zero entries ---


def test_w7d_p1_c3_concurrent_manifest_rmw_multiprocess_zero_lost_entries(tmp_path: Path) -> None:
    reg = tmp_path / "registry.json"
    worker_code = (
        "import sys; sys.path.insert(0, %r); import org_bus, pathlib; "
        "p = pathlib.Path(%r); idx = int(sys.argv[1]); "
        "org_bus._update_manifest_record_locked(p, proj_id='proj', slot=f'slot_{idx}', "
        "rec={'slot': f'slot_{idx}', 'conversation_id': f'cid-{idx}'})"
    ) % (str(SCRIPTS_DIR), str(reg))

    n = 12

    def run_one(i: int) -> int:
        proc = subprocess.run(
            [sys.executable, "-B", "-c", worker_code, str(i)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout
        return i

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        list(ex.map(run_one, range(n)))

    data = json.loads(reg.read_text(encoding="utf-8"))
    slots = {c["slot"] for c in data["conversations"]}
    assert slots == {f"slot_{i}" for i in range(n)}
    assert len(data["conversations"]) == n


# --- 5. Astra P1-C4: blackboard_post(..., supersedes=old_id) rolls back on PermissionError ---


def test_w7d_p1_c4_blackboard_post_supersedes_rolls_back_on_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bb_dir = tmp_path / "blackboard"
    old_entry = org_bus.blackboard_post(
        scope="wave7d",
        kind="note",
        author="tester",
        key="k1",
        message="original",
        blackboard_dir=str(bb_dir),
    )
    old_id = old_entry["id"]

    orig_supersede = org_bus.blackboard_supersede

    def boom_supersede(**kw):
        raise PermissionError("simulated os.replace permission denied")

    monkeypatch.setattr(org_bus, "blackboard_supersede", boom_supersede)
    with pytest.raises(PermissionError, match="simulated os.replace"):
        org_bus.blackboard_post(
            scope="wave7d",
            kind="note",
            author="tester",
            key="k1",
            message="replacement",
            supersedes=old_id,
            blackboard_dir=str(bb_dir),
        )

    monkeypatch.setattr(org_bus, "blackboard_supersede", orig_supersede)
    scope_files = list((bb_dir / "wave7d").glob("*.json"))
    assert len(scope_files) == 1, f"Expected rollback leaving only old entry, got {scope_files}"
    old_after = json.loads(scope_files[0].read_text(encoding="utf-8"))
    assert old_after["id"] == old_id
    assert not old_after.get("superseded_by")


# --- 6. Astra P1-C5: cmd_retire card stamping + linked-worktree central shifts indexing ---


def test_w7d_p1_c5_cmd_retire_stamps_card_and_linked_worktree_indexes_primary_shifts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import argparse

    # Part A: real git init + git worktree add
    primary = tmp_path / "primary_repo"
    linked = tmp_path / "linked_wt"
    primary.mkdir()
    assert subprocess.run(["git", "init", str(primary)], check=True, capture_output=True).returncode == 0
    subprocess.run(["git", "-C", str(primary), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(primary), "config", "user.name", "Test"], check=True)
    (primary / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(primary), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(primary), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(primary), "worktree", "add", "-b", "feat/linked-test", str(linked)],
        check=True,
        capture_output=True,
    )

    central_shifts = tmp_path / "central_shifts"
    (primary / ".ops").mkdir(parents=True, exist_ok=True)
    (primary / ".ops" / "fractalpus.json").write_text(
        json.dumps({"paths": {"shifts_dir": str(central_shifts)}}), encoding="utf-8"
    )
    monkeypatch.chdir(linked)
    monkeypatch.setattr(org_bus, "resolve_project_id", lambda *a, **kw: "proj-test")
    monkeypatch.setattr(org_bus, "_enforce_gh_issue_binding", lambda **kw: None)
    monkeypatch.setattr(org_bus, "_enforce_peer_swarm_fairness", lambda **kw: None)
    monkeypatch.setattr(org_bus, "route_model_for_role", lambda *a, **kw: "m-req")
    monkeypatch.setattr(
        org_bus,
        "create_full_conversation",
        lambda **kw: ({"id": "cid-wt-1", "state": {"runState": "RUNNING"}}, "m-eff"),
    )

    brief = tmp_path / "b.md"
    brief.write_text("do work\n", encoding="utf-8")
    out_dir = tmp_path / "out_wt"
    reg_json = tmp_path / "reg_wt.json"
    args_launch = _make_launch_args(
        slot="wt_slot",
        title="WT Shift",
        level="L2",
        role="builder",
        brief_file=brief,
        out_dir=out_dir,
        shifts_dir=tmp_path / "empty_local_shifts",
        repo_root=linked,
        registry_json=reg_json,
        parent_cid="cid-parent-wt",
    )
    # Use empty explicit shifts_dir? No — test auto-indexing into primary repo's central shifts dir:
    args_launch.shifts_dir = ""
    assert org_bus.cmd_launch_one(args_launch) == 0

    central_card_path = central_shifts / "cid-wt-1.json"
    assert central_card_path.is_file(), f"Expected card in primary central shifts dir: {central_card_path}"
    card_data = json.loads(central_card_path.read_text(encoding="utf-8"))
    assert card_data["parent_conversation_id"] == "cid-parent-wt"

    # Part B: cmd_retire stamps retired=True, active=False, status="retired", retired_utc
    cs_calls: list[tuple[str, dict]] = []

    def fake_cs(method: str, payload: dict):
        cs_calls.append((method, payload))
        if method == "GetConversation":
            return {"conversation": {"id": "cid-wt-1", "annotations": {"title": "WT Shift", "archived": False}}}
        return {"conversation": {"id": "cid-wt-1"}}

    monkeypatch.setattr(org_bus, "call_cs", fake_cs)
    retire_args = argparse.Namespace(
        conversation_id="cid-wt-1",
        archive=True,
        prefix="[SHIFT-ENDED]",
        shifts_dir=str(central_shifts),
        repo_root=str(primary),
        manifest=str(reg_json),
    )
    assert org_bus.cmd_retire(retire_args) == 0
    stamped = json.loads(central_card_path.read_text(encoding="utf-8"))
    assert stamped["retired"] is True
    assert stamped["active"] is False
    assert stamped["status"] == "retired"
    assert stamped.get("retired_utc")
    assert stamped["archived"] is True


# --- 7. Astra P2: null-safety, repeated retire archive preservation, iterative tree, untracked wt, allow_abbrev ---


def test_w7d_p2_null_safety_across_bucket_c_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import argparse

    # _verify_returned_model returns None (raises only on banned model)
    assert org_bus._verify_returned_model({"metadata": None, "annotations": None, "state": None}, "m1") is None

    # cmd_retire & _retire_conversation_quiet with None annotations/metadata/state/tags
    monkeypatch.setattr(
        org_bus,
        "call_cs",
        lambda method, payload: {"conversation": {"id": "cid-null", "annotations": None, "metadata": None, "state": None}},
    )
    retire_args = argparse.Namespace(
        conversation_id="cid-null",
        archive=False,
        prefix="[SHIFT-ENDED]",
        shifts_dir=str(tmp_path),
        repo_root=str(tmp_path),
        manifest="",
    )
    assert org_bus.cmd_retire(retire_args) == 0
    qres = org_bus._retire_conversation_quiet("cid-null", archive=False)
    assert isinstance(qres, dict)

    # _build_status_tree with conversations: None
    tree = org_bus._build_status_tree({"conversations": None}, shifts_dir=tmp_path)
    assert tree["total_nodes"] == 0

    # cmd_status with conversations: None
    mpath = tmp_path / "null_manifest.json"
    mpath.write_text(json.dumps({"conversations": None}), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "status", "--manifest", str(mpath)])
    assert org_bus.main() == 0

    # audit_worktrees with conversations: None
    mpath_audit = tmp_path / "null_audit.json"
    mpath_audit.write_text(json.dumps({"conversations": None}), encoding="utf-8")
    rep, rc = org_bus.audit_worktrees(
        repo_root=tmp_path,
        manifest=str(mpath_audit),
        run_cmd=lambda cmd, **kw: (0, f"worktree {tmp_path}\nbranch refs/heads/main\n", ""),
    )
    assert rc == 0
    assert len(rep["protected"]) == 1


def test_w7d_p2_repeated_cmd_retire_without_archive_preserves_archived_true(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import argparse

    shifts = tmp_path / "shifts"
    card_path = _write_card(
        shifts / "cid-arch.json",
        {
            "conversation_id": "cid-arch",
            "slot": "arch_slot",
            "title": "[SHIFT-ENDED] Arch",
            "archived": True,
            "updated_utc": _recent_utc(),
        },
    )
    update_payloads: list[dict] = []

    def fake_cs(method: str, payload: dict):
        if method == "GetConversation":
            return {
                "conversation": {
                    "id": "cid-arch",
                    "annotations": {"title": "[SHIFT-ENDED] Arch", "archived": True, "tags": ["shift-ended"]},
                }
            }
        update_payloads.append(payload)
        return {"conversation": {"id": "cid-arch"}}

    monkeypatch.setattr(org_bus, "call_cs", fake_cs)
    args = argparse.Namespace(
        conversation_id="cid-arch",
        archive=False,
        prefix="[SHIFT-ENDED]",
        shifts_dir=str(shifts),
        repo_root=str(tmp_path),
        manifest="",
    )
    assert org_bus.cmd_retire(args) == 0
    assert update_payloads[0]["annotations"]["archived"] is True
    stamped = json.loads(card_path.read_text(encoding="utf-8"))
    assert stamped["archived"] is True


def test_w7d_p2_iterative_build_status_tree_deep_chain_dups_and_cycle_descendants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(org_bus, "get_conv_state", lambda cid: "RUNNING")

    # (a) 1100-node chain: no RecursionError, max_depth == 1099, total_nodes == 1100
    chain = [
        {
            "slot": f"n{i}",
            "conversation_id": f"cid-{i}",
            "parent_conversation_id": f"cid-{i-1}" if i > 0 else "",
        }
        for i in range(1100)
    ]
    deep = org_bus._build_status_tree({"conversations": chain}, shifts_dir=tmp_path)
    assert deep["max_depth"] == 1099
    assert deep["total_nodes"] == 1100

    # (b) duplicate CIDs: no dropped nodes, no duplicated children
    dups = [
        {"slot": "root", "conversation_id": "cid-r", "parent_conversation_id": ""},
        {"slot": "child_a", "conversation_id": "cid-c", "parent_conversation_id": "cid-r"},
        {"slot": "child_b", "conversation_id": "cid-c", "parent_conversation_id": "cid-r"},
    ]
    dup_tree = org_bus._build_status_tree({"conversations": dups}, shifts_dir=tmp_path)
    assert dup_tree["total_nodes"] == 3
    all_seen = []
    stack = list(dup_tree["roots"])
    while stack:
        node = stack.pop()
        all_seen.append(node["slot"])
        stack.extend(node.get("children") or [])
    assert sorted(all_seen) == ["child_a", "child_b", "root"]

    # (c) pure cycle with descendants hanging off the cycle
    cyc_entries = [
        {"slot": "a", "conversation_id": "cid-a", "parent_conversation_id": "cid-b"},
        {"slot": "b", "conversation_id": "cid-b", "parent_conversation_id": "cid-a"},
        {"slot": "desc_a", "conversation_id": "cid-da", "parent_conversation_id": "cid-a"},
        {"slot": "desc_b", "conversation_id": "cid-db", "parent_conversation_id": "cid-b"},
    ]
    cyc_tree = org_bus._build_status_tree({"conversations": cyc_entries}, shifts_dir=tmp_path)
    assert cyc_tree["total_nodes"] == 4


def test_w7d_p2_untracked_worktree_without_manifest_not_stale(tmp_path: Path) -> None:
    main_wt = tmp_path / "main"
    extra_wt = tmp_path / "extra_linked"
    main_wt.mkdir()
    extra_wt.mkdir()
    report = org_bus.classify_worktrees(
        [
            {"path": str(main_wt), "branch": "refs/heads/main"},
            {"path": str(extra_wt), "branch": "refs/heads/feat/unknown"},
        ],
        main_repo_root=main_wt,
        active_branches=None,
        active_paths=None,
    )
    assert len(report["untracked"]) == 1
    assert report["untracked"][0]["reason"] == "no_manifest"
    assert report["stale"] == []


@pytest.mark.parametrize("bad_argv", [["status", "--manif", "x.json"], ["retire", "--conv", "cid-1"]])
def test_w7d_p2_cli_rejects_abbreviated_flags(bad_argv: list[str]) -> None:
    proc = subprocess.run(
        [sys.executable, "-B", str(SCRIPTS_DIR / "org_bus.py"), *bad_argv],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    combined = (proc.stderr + proc.stdout).lower()
    assert "unrecognized arguments" in combined or "required: --conversation-id" in combined, combined


# --- 8. Live Schema Catch: all 4 retired signals across status --tree, rebind, prune-cards ---


def test_w7d_all_four_retired_signals_across_status_rebind_and_prune_cards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(org_bus, "get_conv_state", lambda cid: "RUNNING")
    shifts = tmp_path / "shifts"
    now_iso = _recent_utc(0.2)

    cards = {
        "cid-active": {"conversation_id": "cid-active", "slot": "s_active", "level": "L2", "role": "builder", "parent_conversation_id": "cid-old-p", "title": "Active", "updated_utc": now_iso},
        "cid-ret-bool": {"conversation_id": "cid-ret-bool", "slot": "s_bool", "level": "L2", "role": "builder", "parent_conversation_id": "cid-old-p", "title": "Bool", "retired": True, "updated_utc": now_iso},
        "cid-ret-status": {"conversation_id": "cid-ret-status", "slot": "s_status", "level": "L2", "role": "builder", "parent_conversation_id": "cid-old-p", "title": "Status", "status": "retired", "updated_utc": now_iso},
        "cid-ret-utc": {"conversation_id": "cid-ret-utc", "slot": "s_utc", "level": "L2", "role": "builder", "parent_conversation_id": "cid-old-p", "title": "Utc", "retired_utc": now_iso, "updated_utc": now_iso},
        "cid-ret-prefix": {"conversation_id": "cid-ret-prefix", "slot": "s_prefix", "level": "L2", "role": "builder", "parent_conversation_id": "cid-old-p", "title": "[SHIFT-ENDED] Prefix", "updated_utc": now_iso},
        "cid-ret-substr": {"conversation_id": "cid-ret-substr", "slot": "s_substr", "level": "L2", "role": "builder", "parent_conversation_id": "cid-old-p", "title": "Wave 7 [SHIFT-ENDED] Mid", "updated_utc": now_iso},
    }
    for cid, data in cards.items():
        _write_card(shifts / f"{cid}.json", data)

    # 1. status --tree --json excludes all 5 retired cards, keeps only cid-active
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "status", "--tree", "--json", "--shifts-dir", str(shifts)])
    assert org_bus.main() == 0
    tree = json.loads(capsys.readouterr().out)
    assert tree["total_nodes"] == 1
    assert tree["roots"][0]["conversation_id"] == "cid-active"

    # 2. rebind excludes all 5 retired cards, rebinds only cid-active
    out_manifest = tmp_path / "rebound.json"
    reb, rc = org_bus.rebind_children(
        from_parent_cid="cid-old-p",
        new_parent_cid="cid-new-p",
        out_manifest_path=str(out_manifest),
        shifts_dir=str(shifts),
        no_notify=True,
    )
    assert rc == 0
    rebound_cids = {c["conversation_id"] for c in reb["rebound"]}
    assert rebound_cids == {"cid-active"}

    # 3. prune-cards --dry-run reports retired cards without mutating, real run backfills
    dry = org_bus.prune_shift_cards(shifts_dir=str(shifts), dry_run=True)
    assert dry["pruned_count"] >= 4  # status/utc/prefix/substr all lack retired=True/active=False
    real = org_bus.prune_shift_cards(shifts_dir=str(shifts), dry_run=False)
    assert real["pruned_count"] >= 4
    for cid in ("cid-ret-status", "cid-ret-utc", "cid-ret-prefix", "cid-ret-substr"):
        updated = json.loads((shifts / f"{cid}.json").read_text(encoding="utf-8"))
        assert updated["retired"] is True
        assert updated["active"] is False
        assert updated["status"] == "retired"
    still_active = json.loads((shifts / "cid-active.json").read_text(encoding="utf-8"))
    assert "retired" not in still_active


# --- 9. Live Downstream v1.3.0 Field UX: status --tree ASCII/age/--all, rebind guards, send CLI ---


def test_w7d_status_tree_ascii_default_age_filter_and_all_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(org_bus, "get_conv_state", lambda cid: "RUNNING")
    shifts = tmp_path / "shifts"
    fresh = _recent_utc(1.0)
    stale = _recent_utc(72.0)

    _write_card(
        shifts / "cid-fresh.json",
        {
            "conversation_id": "cid-fresh",
            "slot": "l2_fresh",
            "level": "L2",
            "role": "builder",
            "title": "Fresh",
            "ticket_issue": "117",
            "updated_utc": fresh,
        },
    )
    _write_card(
        shifts / "cid-old.json",
        {
            "conversation_id": "cid-old",
            "slot": "l2_old",
            "level": "L2",
            "role": "builder",
            "title": "Old",
            "updated_utc": stale,
        },
    )

    # Default status --tree emits compact ASCII, skips >24h card
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "status", "--tree", "--shifts-dir", str(shifts)])
    assert org_bus.main() == 0
    ascii_out = capsys.readouterr().out.strip()
    assert "l2_fresh" in ascii_out and "L2/builder" in ascii_out and "#117" in ascii_out
    assert "l2_old" not in ascii_out

    # --all --json includes >24h card
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "status", "--tree", "--json", "--all", "--shifts-dir", str(shifts)])
    assert org_bus.main() == 0
    all_tree = json.loads(capsys.readouterr().out)
    assert all_tree["total_nodes"] == 2

    # --max-age-hours 0 --json also includes >24h card
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "status", "--tree", "--json", "--max-age-hours", "0", "--shifts-dir", str(shifts)])
    assert org_bus.main() == 0
    zero_age_tree = json.loads(capsys.readouterr().out)
    assert zero_age_tree["total_nodes"] == 2


def test_w7d_rebind_hard_exclusions_self_loop_l0_peer_exclude_and_only_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shifts = tmp_path / "shifts"
    now_iso = _recent_utc(0.2)
    for cid, data in {
        "cid-target": {"conversation_id": "cid-target", "slot": "target", "level": "L1", "parent_conversation_id": "cid-old", "updated_utc": now_iso},
        "cid-l0": {"conversation_id": "cid-l0", "slot": "l0_peer", "level": "L0", "parent_conversation_id": "cid-old", "updated_utc": now_iso},
        "cid-excl": {"conversation_id": "cid-excl", "slot": "excl", "level": "L2", "parent_conversation_id": "cid-old", "updated_utc": now_iso},
        "cid-dead": {"conversation_id": "cid-dead", "slot": "dead", "level": "L2", "parent_conversation_id": "cid-old", "updated_utc": now_iso},
        "cid-live": {"conversation_id": "cid-live", "slot": "live", "level": "L2", "parent_conversation_id": "cid-old", "updated_utc": now_iso},
    }.items():
        _write_card(shifts / f"{cid}.json", data)

    def fake_cs(method: str, payload: dict):
        cid = payload.get("conversationId")
        if cid == "cid-dead":
            raise RuntimeError("conversation not found")
        return {"conversation": {"id": cid, "annotations": {"archived": False}, "state": {"runState": "RUNNING"}}}

    monkeypatch.setattr(org_bus, "call_cs", fake_cs)
    out_manifest = tmp_path / "rebind_out.json"
    res, rc = org_bus.rebind_children(
        from_parent_cid="cid-old",
        new_parent_cid="cid-target",
        out_manifest_path=str(out_manifest),
        exclude_cids=["cid-excl"],
        only_live=True,
        no_notify=True,
        shifts_dir=str(shifts),
    )
    assert rc == 0
    assert {c["conversation_id"] for c in res["rebound"]} == {"cid-live"}
    skipped_reasons = {s["conversation_id"]: s["reason"] for s in res["skipped"]}
    assert skipped_reasons["cid-target"] == "self_loop"
    assert skipped_reasons["cid-l0"] == "l0_peer"
    assert "cid-excl" in skipped_reasons
    assert "cid-dead" in skipped_reasons


def test_w7d_send_cli_variants_dry_run_and_validation(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        org_bus,
        "send_conversation_message",
        lambda cid, text: sent_calls.append((cid, text)) or {"ok": True},
    )

    # positional cid + --msg --dry-run
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "send", "cid-1", "--msg", "hello", "--dry-run"])
    assert org_bus.main() == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["dry_run"] is True and dry_out["sent"] is False
    assert sent_calls == []

    # --conversation-id + --message live
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "send", "--conversation-id", "cid-2", "--message", "hi there"])
    assert org_bus.main() == 0
    live_out = json.loads(capsys.readouterr().out)
    assert live_out["sent"] is True
    assert sent_calls == [("cid-2", "hi there")]

    # conflicting cid -> rc=2
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "send", "cid-a", "--conversation-id", "cid-b", "--msg", "x"])
    assert org_bus.main() == 2
    capsys.readouterr()

    # missing message -> rc=2
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "send", "cid-a"])
    assert org_bus.main() == 2
    capsys.readouterr()

    # conflicting message -> rc=2
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "send", "cid-a", "--msg", "a", "--message", "b"])
    assert org_bus.main() == 2
    capsys.readouterr()

