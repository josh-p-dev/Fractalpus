"""Behavioral tests for Rev-62 L0 `/goal` session-start continuity & Gemini Carbon High routing."""
from __future__ import annotations

import contextlib
import importlib
import json
import sys
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus_cells import _shared, conversation_create_cell, cs_transport_cell, role_routing_cell
from fractalpus.capability_discovery import record_capability_event

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import org_bus  # noqa: E402
import org_bus_supervisor  # noqa: E402


@contextlib.contextmanager
def _org_bus_facade_binding() -> Iterator[None]:
    prev = _shared.get_org_bus()
    _shared.set_org_bus_module(org_bus)
    try:
        yield
    finally:
        _shared.set_org_bus_module(prev)


@pytest.fixture(autouse=True)
def _bind_registered_org_bus_facade() -> Iterator[None]:
    with _org_bus_facade_binding():
        yield


def _clear_org_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for var in (
        "ANTIGRAVITY_PROJECT_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "FRACTALPUS_CONFIG",
        "FRACTALPUS_BANNED_MODELS",
        "FRACTALPUS_BANNED_MODELS_MODE",
        "FRACTALPUS_UNBAN_MODELS",
        "FRACTALPUS_MODEL_L0",
        "FRACTALPUS_MODEL_L1",
        "FRACTALPUS_MODEL_L2",
        "FRACTALPUS_MODEL_L3",
        "FRACTALPUS_MODEL_WORKER",
        "FRACTALPUS_SHIFTS_DIR",
        "FRACTALPUS_OPS_RUNTIME_DIR",
        "FRACTALPUS_WORKTREE_ROOT",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "no_user_config.json"))
    monkeypatch.setenv("FRACTALPUS_DISABLE_WORKTREE_POOL", "1")


def _write_repo_ops(
    repo: Path,
    *,
    config: dict[str, Any] | None = None,
    mission: dict[str, Any] | None = None,
) -> Path:
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    cfg_payload = config or {
        "antigravity_project_id": "proj-rev62-test",
        "models": {
            "l0": "gemini-4-carbon-high",
            "l1": "gemini-4-neon-high",
            "l2": "gemini-4-neon-medium",
            "l3": "gemini-4-neon-low",
            "worker": "gemini-helium-medium",
        },
        "gear_state": {
            "auto_transmission": True,
            "default": "overdrive",
            "min_gear": "high",
            "max_gear": "overdrive",
        },
        "github": {"repo": "acme/demo-repo", "enforce_issue_binding": False},
    }
    (ops / "fractalpus.json").write_text(json.dumps(cfg_payload, indent=2), encoding="utf-8")
    if mission is not None:
        (ops / "MISSION.json").write_text(json.dumps(mission, indent=2), encoding="utf-8")
    return ops


def _sample_rev62_mission(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "schema_version": "1.0",
        "project": "Fractalpus",
        "scope_repo": "acme/demo-repo",
        "status": "active",
        "revision": 62,
        "superseded_by": None,
        "goal_mode": True,
        "l0_invoke_slash_goal_on_start": True,
        "carry_goal_across_l0_shifts": True,
        "stop_condition": (
            "Rev 62 Founder Directive: Inhabit your own architecture across all 7 pillars "
            "and never stop until Founder explicitly instructs stop."
        ),
        "founder_rev62_inhabit_your_own_architecture_contract": {
            "l0_model": "gemini-4-carbon-high",
            "l0_goal_session_start_invariant": (
                "EVERY L0 shift handoff MUST spawn on gemini-4-carbon-high and invoke /goal on line 1."
            ),
        },
    }
    data.update(overrides)
    return data


def _seed_real_capability_hints(repo: Path) -> None:
    """Seed real capability ledger events so production capability_discovery emits hints."""
    record_capability_event(
        repo,
        stage="available",
        capability_id="shift_rotate_smartscript",
        execution_id="seed-rev62-1",
    )
    record_capability_event(
        repo,
        stage="enabled",
        capability_id="shift_rotate_smartscript",
        execution_id="seed-rev62-2",
    )


def _seed_real_shift_capsule(repo: Path, scope_id: str) -> None:
    """Persist a real verified ShiftCapsuleV1 so production launch loads & prepends it."""
    cap = org_bus.build_shift_capsule(
        scope_id=scope_id,
        wave_id="rev62-stage1",
        git_head_sha="HEAD",
        covered_files=[],
        base_dir=repo,
        verified_receipts=[],
        invariants=[{"text": "Keep Rev 62 active across L0 shifts", "depends_on": []}],
        blackboard_pointers=[],
    )
    verified = org_bus.verify_shift_capsule(cap, base_dir=repo)
    cap_dir = repo / ".ops" / "capsules"
    cap_dir.mkdir(parents=True, exist_ok=True)
    org_bus.save_shift_capsule(cap_dir / f"{scope_id}.json", verified)


def test_l0_launch_one_invokes_slash_goal_at_char_zero_even_with_hints_capsule_and_swarm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo"
    _write_repo_ops(repo, mission=_sample_rev62_mission())
    _seed_real_capability_hints(repo)
    _seed_real_shift_capsule(repo, "l0_shift_43")

    brief = tmp_path / "l0_shift_43_brief.md"
    brief.write_text(
        "/swarm\n# L0 Shift 43 Handoff\nResume Rev 62 Stage-1 rollout.\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "out_l0"
    shifts_dir = tmp_path / "shifts"

    captured_payloads: list[dict[str, Any]] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "UpdateConversation":
            return {"ok": True}
        assert method == "CreateConversation"
        captured_payloads.append(payload)
        return {
            "conversation": {
                "id": "cid-l0-shift-43",
                "model": payload["model"],
                "state": {"runState": "RUN_STATE_RUNNING"},
            }
        }

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "launch-one",
            "--slot",
            "l0_shift_43",
            "--title",
            "[L0] Shift 43 — Rev 62",
            "--level",
            "L0",
            "--role",
            "coordinator",
            "--auto-role-layer",
            "--brief-file",
            str(brief),
            "--output-dir",
            str(out_dir),
            "--repo-root",
            str(repo),
            "--shifts-dir",
            str(shifts_dir),
            "--no-gh-issue",
        ],
    )

    rc = org_bus.main()
    assert rc == 0
    rec = json.loads(capsys.readouterr().out)
    assert rec["model"] == "gemini-4-carbon-high"
    assert rec["goal_mode"] is True
    assert rec["l0_goal_line_1"].startswith("[goal](slashCommand;goal) ")

    assert len(captured_payloads) == 1
    payload = captured_payloads[0]
    assert payload["model"] == "gemini-4-carbon-high"
    prompt_text = payload["prompt"][0]["text"]
    first_line = prompt_text.splitlines()[0]

    # Char 0 MUST be `[goal](slashCommand;goal) ` — NEVER buried under `/swarm`, capability hints, capsule, or role layer.
    assert prompt_text.startswith("[goal](slashCommand;goal) ")
    assert not first_line.startswith("/swarm")
    assert "## Active Mission Goal Directive" in prompt_text
    assert "Inhabit your own architecture across all 7 pillars" in prompt_text
    assert "EVERY L0 shift handoff MUST spawn on gemini-4-carbon-high" in prompt_text
    assert "## Situational Capability Hints" in prompt_text
    assert "Keep Rev 62 active across L0 shifts" in prompt_text
    assert "# L0 Shift 43 Handoff" in prompt_text
    # Hints and capsule appear strictly AFTER line 1
    assert prompt_text.index("## Situational Capability Hints") > len(first_line)
    assert prompt_text.index("Keep Rev 62 active across L0 shifts") > len(first_line)
    # Stripped leading /swarm must not reappear as a standalone slash line
    assert not any(ln.strip() == "/swarm" for ln in prompt_text.splitlines())


@pytest.mark.parametrize("flag_name", [
    "goal_mode",
    "carry_goal_across_l0_shifts",
    "l0_invoke_slash_goal_on_start",
])
def test_l0_goal_activates_from_any_single_mission_flag_and_ignores_inactive_mission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flag_name: str,
) -> None:
    _clear_org_env(monkeypatch, tmp_path)
    repo = tmp_path / f"repo_{flag_name}"
    mission = _sample_rev62_mission(
        goal_mode=False,
        carry_goal_across_l0_shifts=False,
        l0_invoke_slash_goal_on_start=False,
    )
    mission[flag_name] = True
    _write_repo_ops(repo, mission=mission)

    prompt_out, meta = conversation_create_cell.apply_l0_goal_prompt(
        "# Fresh L0 Shift\nContinue wave.",
        level="L0",
        cwd=repo,
    )
    assert meta is not None and meta["goal_mode"] is True
    assert prompt_out.startswith("[goal](slashCommand;goal) ")
    assert "Inhabit your own architecture across all 7 pillars" in prompt_out

    # Idempotent: applying a second time produces byte-for-byte identical prompt with no double /goal
    prompt_second, _ = conversation_create_cell.apply_l0_goal_prompt(
        prompt_out,
        level="L0",
        cwd=repo,
    )
    assert prompt_second == prompt_out
    assert not prompt_second.startswith("[goal](slashCommand;goal) [goal](slashCommand;goal)")
    assert not prompt_second.startswith("/goal /goal")

    # Inactive or superseded MISSION.json must NOT inject /goal
    inactive_repo = tmp_path / f"inactive_{flag_name}"
    _write_repo_ops(
        inactive_repo,
        mission=_sample_rev62_mission(status="completed"),
    )
    raw = "# Regular L0 Brief\nDo check.\n"
    unchanged, meta_inactive = conversation_create_cell.apply_l0_goal_prompt(
        raw, level="L0", cwd=inactive_repo
    )
    assert meta_inactive is None
    assert unchanged == raw

    superseded_repo = tmp_path / f"superseded_{flag_name}"
    _write_repo_ops(
        superseded_repo,
        mission=_sample_rev62_mission(superseded_by="rev63"),
    )
    unchanged_sup, meta_sup = conversation_create_cell.apply_l0_goal_prompt(
        raw, level="L0", cwd=superseded_repo
    )
    assert meta_sup is None
    assert unchanged_sup == raw


@pytest.mark.parametrize("child_level", ["L1", "L2", "L3"])
def test_child_levels_preserve_swarm_on_line_1_even_when_mission_goal_mode_active(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    child_level: str,
) -> None:
    _clear_org_env(monkeypatch, tmp_path)
    repo = tmp_path / f"repo_{child_level.lower()}"
    _write_repo_ops(repo, mission=_sample_rev62_mission())
    _seed_real_capability_hints(repo)

    brief = tmp_path / f"brief_{child_level.lower()}.md"
    brief.write_text(f"/swarm\n# {child_level} Task\nExecute scoped lane.\n", encoding="utf-8")
    out_dir = tmp_path / f"out_{child_level.lower()}"
    shifts_dir = tmp_path / f"shifts_{child_level.lower()}"

    captured: list[dict[str, Any]] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "UpdateConversation":
            return {"ok": True}
        captured.append(payload)
        return {"conversation": {"id": f"cid-{child_level.lower()}-1", "model": payload["model"]}}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "launch-one",
            "--slot",
            f"slot_{child_level.lower()}",
            "--title",
            f"[{child_level}] Scoped Work",
            "--level",
            child_level,
            "--role",
            "builder",
            "--auto-role-layer",
            "--brief-file",
            str(brief),
            "--output-dir",
            str(out_dir),
            "--repo-root",
            str(repo),
            "--shifts-dir",
            str(shifts_dir),
            "--no-gh-issue",
        ],
    )

    assert org_bus.main() == 0
    assert len(captured) == 1
    prompt_text = captured[0]["prompt"][0]["text"]
    assert prompt_text.startswith(("[swarm](slashCommand;swarm)\n", "/swarm\n"))
    assert not prompt_text.startswith(("[goal](slashCommand;goal) ", "/goal "))
    assert "## Active Mission Goal Directive" not in prompt_text
    assert "## Situational Capability Hints" in prompt_text
    assert "carbon" not in captured[0]["model"].lower()


def test_explicit_goal_flag_works_for_l0_and_is_rejected_for_children(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo_no_mission"
    _write_repo_ops(repo, mission=None)

    brief = tmp_path / "brief.md"
    brief.write_text("# Direct Goal Launch\nBody.\n", encoding="utf-8")
    shifts_dir = tmp_path / "shifts"
    captured: list[dict[str, Any]] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "UpdateConversation":
            return {"ok": True}
        captured.append(payload)
        return {"conversation": {"id": "cid-l0-flag", "model": payload["model"]}}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "launch-one",
            "--slot",
            "l0_explicit_goal",
            "--title",
            "[L0] Explicit Goal",
            "--level",
            "L0",
            "--goal",
            "Complete Rev 62 Stage-1 live upgrade",
            "--brief-file",
            str(brief),
            "--output-dir",
            str(tmp_path / "out_l0_flag"),
            "--repo-root",
            str(repo),
            "--shifts-dir",
            str(shifts_dir),
            "--no-gh-issue",
        ],
    )
    assert org_bus.main() == 0
    assert len(captured) == 1
    assert captured[0]["prompt"][0]["text"].startswith("[goal](slashCommand;goal) Complete Rev 62 Stage-1 live upgrade\n")

    # --goal on non-L0 is strictly rejected
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "launch-one",
            "--slot",
            "l1_bad_goal",
            "--title",
            "[L1] Bad Goal",
            "--level",
            "L1",
            "--goal",
            "--brief-file",
            str(brief),
            "--output-dir",
            str(tmp_path / "out_l1_bad"),
            "--repo-root",
            str(repo),
            "--shifts-dir",
            str(shifts_dir),
            "--no-gh-issue",
        ],
    )
    with pytest.raises(ValueError, match="strictly restricted to L0"):
        org_bus.main()


def test_gemini_carbon_high_allowed_for_l0_and_strictly_banned_for_children(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo_carbon"
    # Deliberately omit gears.*.models.l0 overrides so plugin default gears would try neon-xhigh
    # if L0 routing failed to honor models.l0 from .ops/fractalpus.json!
    _write_repo_ops(repo, mission=_sample_rev62_mission())

    # 1. Both carbon slugs pass L0 validation and are rejected for child tiers
    for slug in ("gemini-4-carbon-high", "gemini-carbon-high"):
        org_bus.validate_child_model(slug, allow_l0=True, cwd=repo)
        with pytest.raises(ValueError, match="forbidden"):
            org_bus.validate_child_model(slug, allow_l0=False, cwd=repo)

    # 2. L0 routing honors models.l0 ("gemini-4-carbon-high") without silent downgrade by auto_transmission/gears
    routed_l0 = role_routing_cell.route_model_for_role(
        "L0",
        "coordinator",
        cwd=repo,
        title="L0 Shift 43",
        brief_text="Routine status check",
        use_jev=False,
        emit_ledger=False,
    )
    assert routed_l0 == "gemini-4-carbon-high"

    # 3. create_full_conversation authorizes L0 via level="L0" even if allow_l0 wasn't explicitly set
    captured: list[dict[str, Any]] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "UpdateConversation":
            return {"ok": True}
        captured.append(payload)
        # Simulate ConversationService echoing canonical alias gemini-carbon-high
        return {"conversation": {"id": "cid-carbon-l0", "model": "gemini-carbon-high"}}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)
    conv, used_model = org_bus.create_full_conversation(
        project_id="proj-rev62-test",
        title="[L0] Direct Carbon",
        model="gemini-4-carbon-high",
        tags=["l0"],
        prompt_text="# Direct L0\nContinue mission.",
        level="L0",
        cwd=repo,
    )
    assert conv["id"] == "cid-carbon-l0"
    assert used_model == "gemini-4-carbon-high"
    assert captured[0]["prompt"][0]["text"].startswith("[goal](slashCommand;goal) ")

    # 4. Child tiers (L1/L2/L3/worker) reject carbon both pre-create and post-create
    for lvl in ("L1", "L2", "L3", "worker"):
        with pytest.raises(ValueError, match="forbidden"):
            org_bus.create_full_conversation(
                project_id="proj-rev62-test",
                title=f"[{lvl}] Illegal Carbon",
                model="gemini-4-carbon-high",
                tags=[lvl.lower()],
                prompt_text="/swarm\nDo work.",
                level=lvl,
                cwd=repo,
            )

    # Post-create verification rejects carbon returned for a child tier
    monkeypatch.setattr(
        org_bus,
        "call_cs",
        lambda method, payload: {"conversation": {"id": "cid-bad-child", "model": "gemini-4-carbon-high"}},
    )
    with pytest.raises(conversation_create_cell.PostCreateVerificationError, match="banned model"):
        org_bus.create_full_conversation(
            project_id="proj-rev62-test",
            title="[L2] Server Returned Carbon",
            model="gemini-4-neon-medium",
            tags=["l2"],
            prompt_text="/swarm\nDo work.",
            level="L2",
            cwd=repo,
        )


def test_rotate_shift_for_l0_preserves_slash_goal_line_1_and_carbon_high_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo_rot"
    _write_repo_ops(repo, mission=_sample_rev62_mission())
    hf_out = tmp_path / "handoff_l0"
    shifts_dir = tmp_path / "shifts_rot"

    monkeypatch.setattr(
        org_bus,
        "collect_live_shift_snapshot",
        lambda **kwargs: {
            "collected_utc": "2026-12-27T02:45:00Z",
            "repo_root": str(repo),
            "ops_dir": str(tmp_path / "ops_runtime"),
            "git_head": "ae79a08",
            "git_status": "## main",
            "worktrees": [],
            "open_prs": [],
            "open_issues": [],
            "children": [],
        },
    )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "rotate-shift",
            "--shift-id",
            "l0-shift-43",
            "--role-level",
            "L0",
            "--repo-root",
            str(repo),
            "--ops-dir",
            str(tmp_path / "ops_runtime"),
            "--handoff-out",
            str(hf_out),
            "--no-retire",
        ],
    )
    assert org_bus.main() == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["handoff_valid"] is True
    assert receipt["l0_continuity"]["model"] == "gemini-4-carbon-high"
    assert receipt["l0_continuity"]["goal_mode"] is True
    assert receipt["l0_continuity"]["slash_goal_line_1"].startswith("[goal](slashCommand;goal) ")

    hf_json = json.loads((hf_out / "SHIFT_HANDOFF.json").read_text(encoding="utf-8"))
    assert hf_json["l0_model"] == "gemini-4-carbon-high"
    assert hf_json["goal_mode"] is True
    assert hf_json["l0_invoke_slash_goal_on_start"] is True
    assert hf_json["l0_goal_line_1"].startswith("[goal](slashCommand;goal) ")
    assert "Inhabit your own architecture across all 7 pillars" in hf_json["active_goal_directive"]
    assert hf_json["l0_successor_launch"]["model"] == "gemini-4-carbon-high"
    assert hf_json["l0_successor_launch"]["prompt_line_1"].startswith("[goal](slashCommand;goal) ")

    hf_md_path = hf_out / "SHIFT_HANDOFF.md"
    hf_md = hf_md_path.read_text(encoding="utf-8")
    assert hf_md.startswith("[goal](slashCommand;goal) ")
    assert "gemini-4-carbon-high" in hf_md
    assert "Inhabit your own architecture across all 7 pillars" in hf_md

    # End-to-end: launching next L0 shift directly from rotated SHIFT_HANDOFF.md preserves
    # single `/goal ` on line 1 (no double prefix!) and spawns on gemini-4-carbon-high.
    captured_rpc: list[dict[str, Any]] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "UpdateConversation":
            return {"ok": True}
        captured_rpc.append(payload)
        return {"conversation": {"id": "cid-l0-shift-44", "model": payload["model"]}}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "launch-one",
            "--slot",
            "l0_shift_44",
            "--title",
            "[L0] Shift 44",
            "--level",
            "L0",
            "--role",
            "coordinator",
            "--auto-role-layer",
            "--brief-file",
            str(hf_md_path),
            "--output-dir",
            str(tmp_path / "out_l0_44"),
            "--repo-root",
            str(repo),
            "--shifts-dir",
            str(shifts_dir),
            "--no-gh-issue",
        ],
    )
    assert org_bus.main() == 0
    assert len(captured_rpc) == 1
    assert captured_rpc[0]["model"] == "gemini-4-carbon-high"
    launched_prompt = captured_rpc[0]["prompt"][0]["text"]
    assert launched_prompt.startswith("[goal](slashCommand;goal) ")
    assert not launched_prompt.startswith("[goal](slashCommand;goal) [goal](slashCommand;goal)")
    assert not launched_prompt.startswith("/goal /goal")
    assert launched_prompt.count("## Active Mission Goal Directive") == 1


def test_manifest_batch_launch_applies_goal_for_l0_and_preserves_swarm_for_l1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo_manifest"
    _write_repo_ops(repo, mission=_sample_rev62_mission())
    _seed_real_capability_hints(repo)

    from datetime import datetime, timedelta, timezone
    from fractalpus.planner_council.contract import default_contract_path, seal_plan_contract

    _contract = seal_plan_contract(
        work_id="manifest",
        repo="acme/demo-repo",
        base_sha="d43cf294",
        owned_globs=["src/l0.py", "src/l1.py"],
        intent="test manifest batch launch goal continuity for L0 and swarm preservation for L1",
        alternatives_rejected=["single-lane"],
        invariants=["L0 starts with /goal", "L1 starts with /swarm"],
        verification=["pytest tests/test_rev62_l0_goal_continuity.py"],
        consumer_wiring_proof={
            "producer_paths": ["fractalpus/bus/launch.py"],
            "runtime_callers": ["cmd_launch"],
            "autonomic_trigger": "bus launch --manifest",
        },
        council_seats=["a1_proposer", "a2_skeptic"],
        independent_verifier="codex",
        a2_skeptic_verdict="SEALED",
        expiry=(datetime.now(timezone.utc) + timedelta(days=7)).isoformat().replace("+00:00", "Z"),
    )
    _cpath = default_contract_path(repo, "manifest")
    _cpath.parent.mkdir(parents=True, exist_ok=True)
    _cpath.write_text(json.dumps(_contract.to_dict()), encoding="utf-8")

    l0_brief = tmp_path / "l0_brief.md"
    l0_brief.write_text("/swarm\n# L0 Manifest Rotation\nRun Rev 62.\n", encoding="utf-8")
    l1_brief = tmp_path / "l1_brief.md"
    l1_brief.write_text("/swarm\n# L1 Domain Lead\nRun Stage-1.\n", encoding="utf-8")

    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "project_id": "proj-rev62-test",
                "no_gh_issue": True,
                "conversations": [
                    {
                        "slot": "l0_next",
                        "title": "[L0] Shift Next",
                        "level": "L0",
                        "role": "coordinator",
                        "brief_file": str(l0_brief),
                        "output_dir": str(tmp_path / "out_m_l0"),
                        "auto_role_layer": True,
                    },
                    {
                        "slot": "l1_lead",
                        "title": "[L1] Domain Lead",
                        "level": "L1",
                        "role": "coordinator",
                        "brief_file": str(l1_brief),
                        "output_dir": str(tmp_path / "out_m_l1"),
                        "auto_role_layer": True,
                    },
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    captured_by_title: dict[str, dict[str, Any]] = {}

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "UpdateConversation":
            return {"ok": True}
        captured_by_title[payload["title"]] = payload
        return {
            "conversation": {
                "id": f"cid-{len(captured_by_title)}",
                "model": payload["model"],
                "state": {"runState": "RUN_STATE_RUNNING"},
            }
        }

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "launch",
            "--manifest",
            str(manifest_path),
            "--repo-root",
            str(repo),
            "--shifts-dir",
            str(tmp_path / "shifts_m"),
        ],
    )
    assert org_bus.main() == 0

    l0_payload = captured_by_title["[L0] Shift Next"]
    l1_payload = captured_by_title["[L1] Domain Lead"]
    assert l0_payload["model"] == "gemini-4-carbon-high"
    assert l0_payload["prompt"][0]["text"].startswith("[goal](slashCommand;goal) ")
    assert "Inhabit your own architecture across all 7 pillars" in l0_payload["prompt"][0]["text"]

    assert l1_payload["model"] != "gemini-4-carbon-high"
    assert "carbon" not in l1_payload["model"].lower()
    assert l1_payload["prompt"][0]["text"].startswith(("[swarm](slashCommand;swarm)\n", "/swarm\n"))
    assert "## Active Mission Goal Directive" not in l1_payload["prompt"][0]["text"]


def test_build_dry_role_prompt_preserves_both_goal_and_swarm_on_line_1(tmp_path: Path) -> None:
    goal_brief = "/goal Ship Rev 62 continuously\n\n# Body\nWork."
    rendered_goal = role_routing_cell.build_dry_role_prompt(
        goal_brief, level="L0", role="coordinator"
    )
    assert rendered_goal.startswith(("[goal](slashCommand;goal) Ship Rev 62 continuously\n\n", "/goal Ship Rev 62 continuously\n\n"))
    assert "L0" in rendered_goal
    assert "gemini-4-neon-xhigh" in rendered_goal

    swarm_brief = "/swarm\n# Child Body\nWork."
    rendered_swarm = role_routing_cell.build_dry_role_prompt(
        swarm_brief, level="L2", role="builder"
    )
    assert rendered_swarm.startswith(("[swarm](slashCommand;swarm)\n\n", "/swarm\n\n"))
    assert "# Child Body" in rendered_swarm

    # Verify org_bus_supervisor.resolve_l0_rotation_continuity directly as well
    repo = tmp_path / "repo_sup"
    _write_repo_ops(repo, mission=_sample_rev62_mission())
    cont = org_bus_supervisor.resolve_l0_rotation_continuity(repo)
    assert cont["model"] == "gemini-4-carbon-high"
    assert cont["allow_l0"] is True
    assert cont["goal_mode"] is True
    assert cont["slash_goal_line_1"].startswith("[goal](slashCommand;goal) ")


def test_rotate_shift_validates_l0_successor_before_retiring_old_cid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo_bad_l0"
    _write_repo_ops(
        repo,
        config={
            "antigravity_project_id": "proj-rev62-test",
            "models": {
                "l0": "claude-opus-4",
                "l1": "gemini-4-neon-high",
                "l2": "gemini-4-neon-medium",
                "worker": "gemini-helium-medium",
            },
        },
        mission=_sample_rev62_mission(),
    )
    retired_calls: list[str] = []

    def fake_retire(cid: str, **kwargs: Any) -> dict[str, Any]:
        retired_calls.append(cid)
        return {"retired": cid, "archived": True}

    ns = type(
        "Args",
        (),
        {
            "shift_id": "l0-bad-model",
            "role_level": "L0",
            "conversation_id": "cid-old-l0",
            "new_conversation_id": "",
            "parent_cid": "human",
            "trigger_level": "yellow",
            "trigger_reason": ["yellow"],
            "intent": "rotate",
            "next_move": [],
            "manifest": "",
            "repo_root": str(repo),
            "ops_dir": "",
            "current_md": "",
            "handoff_out": str(tmp_path / "hf_bad"),
            "no_retire": False,
            "dry_run": False,
            "archive": True,
            "recursive": False,
            "shifts_dir": "",
            "artifact_dir": "",
        },
    )()

    with pytest.raises(ValueError, match="banned"):
        org_bus_supervisor.cmd_rotate_shift(
            ns,
            retire_fn=fake_retire,
            snapshot_fn=lambda **kw: {
                "collected_utc": "2026-12-27T03:00:00Z",
                "repo_root": str(repo),
                "ops_dir": str(repo / ".ops"),
                "git_head": "ae79a08",
                "git_status": "## main",
                "worktrees": [],
                "open_prs": [],
                "open_issues": [],
                "children": [],
            },
        )
    assert retired_calls == []


def test_l0_goal_reconciles_mission_replacement_deactivation_and_explicit_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo_reconcile"
    _write_repo_ops(repo, mission=_sample_rev62_mission(stop_condition="Mission First Directive"))

    first_prompt, meta1 = conversation_create_cell.apply_l0_goal_prompt(
        "# Handoff Body\nKeep going.\n",
        level="L0",
        cwd=repo,
    )
    assert meta1 is not None
    assert first_prompt.startswith("[goal](slashCommand;goal) Mission First Directive\n")
    assert "Mission First Directive" in first_prompt

    # Replace MISSION.json with a new mission: re-applying MUST update both line 1 and directive block.
    _write_repo_ops(
        repo,
        mission=_sample_rev62_mission(revision=63, stop_condition="Mission Second Directive"),
    )
    second_prompt, meta2 = conversation_create_cell.apply_l0_goal_prompt(
        first_prompt,
        level="L0",
        cwd=repo,
    )
    assert meta2 is not None
    assert second_prompt.startswith("[goal](slashCommand;goal) Mission Second Directive\n")
    assert "Mission Second Directive" in second_prompt
    assert "Mission First Directive" not in second_prompt
    assert "# Handoff Body" in second_prompt

    # Explicit replacement directive overrides current line 1 cleanly.
    override_prompt, meta_ov = conversation_create_cell.apply_l0_goal_prompt(
        second_prompt,
        level="L0",
        cwd=repo,
        explicit_goal="Explicit Override Directive",
    )
    assert meta_ov is not None
    assert override_prompt.startswith("[goal](slashCommand;goal) Explicit Override Directive\n")
    assert "# Handoff Body" in override_prompt

    # Deactivating MISSION.json strips the auto-generated `/goal` and directive block.
    _write_repo_ops(
        repo,
        mission=_sample_rev62_mission(status="completed", stop_condition="Mission Second Directive"),
    )
    deactivated_prompt, meta_off = conversation_create_cell.apply_l0_goal_prompt(
        second_prompt,
        level="L0",
        cwd=repo,
    )
    assert meta_off is None
    assert not deactivated_prompt.startswith(("[goal](slashCommand;goal) ", "/goal "))
    assert "Mission Second Directive" not in deactivated_prompt
    assert "# Handoff Body" in deactivated_prompt


def test_l0_silent_downgrade_quarantined_and_unknown_level_denied_l0_privileges(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo_downgrade"
    _write_repo_ops(repo, mission=_sample_rev62_mission())

    # Server silently downgrading Carbon -> Neon High for L0 MUST raise PostCreateVerificationError.
    monkeypatch.setattr(
        org_bus,
        "call_cs",
        lambda method, payload: {"conversation": {"id": "cid-downgraded", "model": "gemini-4-neon-high"}},
    )
    with pytest.raises(
        conversation_create_cell.PostCreateVerificationError,
        match="silently downgraded or mismatched L0 model",
    ) as exc_info:
        org_bus.create_full_conversation(
            project_id="proj-rev62-test",
            title="[L0] No Silent Downgrade",
            model="gemini-4-carbon-high",
            tags=["l0"],
            prompt_text="# L0\nWork.",
            level="L0",
            cwd=repo,
        )
    assert exc_info.value.conversation_id == "cid-downgraded"
    assert exc_info.value.returned_model == "gemini-4-neon-high"

    # Unknown level must NOT default to L0 authorization.
    with pytest.raises(ValueError, match="forbidden"):
        org_bus.create_full_conversation(
            project_id="proj-rev62-test",
            title="Unknown Level Carbon",
            model="gemini-4-carbon-high",
            tags=[],
            prompt_text="# Unknown\nWork.",
            level="invalid-level",
            cwd=repo,
        )


def test_relative_ops_dir_anchored_to_target_repo_and_role_override_does_not_downgrade_l0(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch, tmp_path)
    caller_repo = tmp_path / "caller_repo"
    target_repo = tmp_path / "target_repo"
    _write_repo_ops(caller_repo, mission=_sample_rev62_mission(stop_condition="Caller Repo Mission"))
    (caller_repo / "custom_ops").mkdir(parents=True, exist_ok=True)
    (caller_repo / "custom_ops" / "MISSION.json").write_text(
        json.dumps(_sample_rev62_mission(stop_condition="Caller Custom Ops Mission")),
        encoding="utf-8",
    )

    _write_repo_ops(
        target_repo,
        config={
            "antigravity_project_id": "proj-target",
            "models": {
                "l0": "gemini-4-carbon-high",
                "l1": "gemini-4-neon-high",
                "l2": "gemini-4-neon-medium",
                "worker": "gemini-helium-medium",
                "role_overrides": {"coordinator": "gemini-4-neon-high"},
            },
        },
        mission=_sample_rev62_mission(stop_condition="Target Default Mission"),
    )
    (target_repo / "custom_ops").mkdir(parents=True, exist_ok=True)
    (target_repo / "custom_ops" / "MISSION.json").write_text(
        json.dumps(_sample_rev62_mission(stop_condition="Target Custom Ops Mission")),
        encoding="utf-8",
    )

    monkeypatch.chdir(caller_repo)
    cont = org_bus_supervisor.resolve_l0_rotation_continuity(
        target_repo,
        ops_dir="custom_ops",
    )
    assert cont["model"] == "gemini-4-carbon-high"
    assert cont["active_goal_directive"] == "Target Custom Ops Mission"
    assert "Caller" not in cont["slash_goal_line_1"]

    # role_overrides.coordinator must not silently downgrade L0 away from models.l0
    routed_l0 = role_routing_cell.route_model_for_role(
        "L0",
        "coordinator",
        cwd=target_repo,
        use_jev=False,
        emit_ledger=False,
    )
    assert routed_l0 == "gemini-4-carbon-high"


def test_manifest_auto_goal_does_not_stick_after_mission_deactivation_on_force_relaunch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo_sticky"
    _write_repo_ops(repo, mission=_sample_rev62_mission(stop_condition="Active Mission A"))

    brief = tmp_path / "l0_brief.md"
    brief.write_text("# Plain L0 Shift\nDo work.\n", encoding="utf-8")
    manifest_path = tmp_path / "manifest_sticky.json"
    manifest_path.write_text(
        json.dumps(
            {
                "project_id": "proj-rev62-test",
                "no_gh_issue": True,
                "conversations": [
                    {
                        "slot": "l0_slot",
                        "title": "[L0] Shift Sticky Check",
                        "level": "L0",
                        "role": "coordinator",
                        "brief_file": str(brief),
                        "output_dir": str(tmp_path / "out_sticky"),
                    }
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    prompts_sent: list[str] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "UpdateConversation":
            return {"ok": True}
        prompts_sent.append(payload["prompt"][0]["text"])
        return {"conversation": {"id": f"cid-sticky-{len(prompts_sent)}", "model": payload["model"]}}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "launch",
            "--manifest",
            str(manifest_path),
            "--repo-root",
            str(repo),
            "--shifts-dir",
            str(tmp_path / "shifts_sticky"),
        ],
    )
    assert org_bus.main() == 0
    assert len(prompts_sent) == 1
    assert prompts_sent[0].startswith("[goal](slashCommand;goal) Active Mission A\n")

    # Deactivate MISSION.json and force-relaunch: MUST NOT resurrect /goal!
    _write_repo_ops(repo, mission=_sample_rev62_mission(status="completed", stop_condition="Active Mission A"))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "launch",
            "--manifest",
            str(manifest_path),
            "--force-relaunch",
            "--repo-root",
            str(repo),
            "--shifts-dir",
            str(tmp_path / "shifts_sticky"),
        ],
    )
    assert org_bus.main() == 0
    assert len(prompts_sent) == 2
    assert not prompts_sent[1].startswith(("[goal](slashCommand;goal) ", "/goal "))
    assert "# Plain L0 Shift" in prompts_sent[1]


def test_org_bus_facade_fixture_overrides_scripts_org_bus_registration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch, tmp_path)
    monkeypatch.delenv("ANTIGRAVITY_LS_ADDRESS", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CSRF_TOKEN", raising=False)
    repo = tmp_path / "repo_alias"
    _write_repo_ops(repo, mission=_sample_rev62_mission())

    # Simulate another test module registering a distinct scripts.org_bus object
    # in _shared._ORG_BUS_MOD during shard collection.
    scripts_org_bus = importlib.import_module("scripts.org_bus")
    distinct_scripts_org_bus = types.ModuleType("scripts.org_bus")
    distinct_scripts_org_bus.validate_child_model = scripts_org_bus.validate_child_model  # type: ignore[attr-defined]
    distinct_scripts_org_bus._verify_returned_model = scripts_org_bus._verify_returned_model  # type: ignore[attr-defined]
    distinct_scripts_org_bus.call_cs = cs_transport_cell.call_cs  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "scripts.org_bus", distinct_scripts_org_bus)
    _shared.set_org_bus_module(distinct_scripts_org_bus)
    assert _shared.get_org_bus() is distinct_scripts_org_bus
    assert _shared.get_org_bus() is not org_bus

    calls: list[str] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append(method)
        if method == "UpdateConversation":
            return {"ok": True}
        return {"conversation": {"id": "cid-alias-ok", "model": payload["model"]}}

    def fail_transport(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("cs_transport_cell.call_cs must not be reached")

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)
    monkeypatch.setattr(cs_transport_cell, "call_cs", fail_transport)

    with _org_bus_facade_binding():
        assert _shared.get_org_bus() is org_bus
        conv, used_model = org_bus.create_full_conversation(
            project_id="proj-rev62-test",
            title="[L0] Alias Safe",
            model="gemini-4-carbon-high",
            tags=["l0"],
            prompt_text="# L0\nCheck alias isolation.",
            level="L0",
            cwd=repo,
        )

    assert conv["id"] == "cid-alias-ok"
    assert used_model == "gemini-4-carbon-high"
    assert calls[0] == "CreateConversation"
    assert _shared.get_org_bus() is distinct_scripts_org_bus
