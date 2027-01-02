"""Behavioral /anti-monkey-paw proof for WIRE-1 (#9845): repo-stack squad guards & live retire outcome hooks."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.bus import retire as bus_retire
from fractalpus.bus.retire_cells.outcome_hooks import (
    _record_active_bai_and_specialist_memory_on_retire,
)
from fractalpus.roles.outcomes import (
    AUTO_EVOLVE_STATE_REL_PATH,
    OUTCOMES_REL_PATH,
    SPECIALIZATION_OUTCOMES_REL_PATH,
    RoleOutcomeV1,
    auto_evolve_trigger,
    record_role_outcome,
)
from fractalpus.specialization.models import SquadBlueprintV1, SquadMemberV1
from fractalpus.specialization.squads import (
    detect_repo_stack_markers,
    is_squad_compatible_with_repo,
)
from fractalpus.specialization.store import SpecializationStore
from fractalpus.squads.catalog import match_lane_to_speciated_squad
from fractalpus.squads.speciation_engine import (
    resolve_squad_for_task,
    scan_repo_stack_telemetry,
)


def _read_jsonl(path: Path) -> list[dict[str, object]]:
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _make_pure_python_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        '[project]\nname = "pure-py-demo"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (root / "scripts").mkdir(parents=True)
    (root / "scripts" / "check_hygiene.py").write_text("print('ok')\n", encoding="utf-8")
    (root / "src").mkdir(parents=True)
    (root / "src" / "blood_bridge.py").write_text("def bridge(): return 1\n", encoding="utf-8")
    (root / "src" / "worker_pool.py").write_text("def run(): return 2\n", encoding="utf-8")
    (root / "src" / "kv_store.py").write_text("def get(k): return k\n", encoding="utf-8")
    # Directories that must be ignored by stack scans
    egg = root / "pure_py_demo.egg-info"
    egg.mkdir()
    (egg / "PKG-INFO").write_text("Name: pure-py-demo\n", encoding="utf-8")
    nested = root / ".worktrees" / "wt-godot"
    nested.mkdir(parents=True)
    (nested / "project.godot").write_text("[application]\n", encoding="utf-8")
    (nested / "package.blood").write_text("package nested\n", encoding="utf-8")
    (nested / "wrangler.toml").write_text("name = 'nested'\n", encoding="utf-8")
    return root


def _stale_squad(squad_id: str, domain_sig: str, task_family: str) -> SquadBlueprintV1:
    return SquadBlueprintV1(
        squad_id=squad_id,
        version="1.0",
        domain_signature=domain_sig,
        task_families=(task_family,),
        state="ACTIVE",
        topology_mode="architect_build_verify",
        members=(
            SquadMemberV1(
                slot_suffix="builder",
                base_role="builder",
                overlay_id=f"stale-{squad_id}",
                domain_focus=domain_sig,
                owned_globs=("scripts/**", "src/**"),
                level="worker",
                instructions_delta=(
                    "Stale persisted squad instructions kept long enough to satisfy "
                    "the minimum overlay character threshold for firewall validation."
                ),
            ),
        ),
        firewall_receipt_sha256="a" * 64,
        reason="stale cross-repo bleed fixture",
        created_utc="2026-12-01T00:00:00Z",
        updated_utc="2026-12-01T00:00:00Z",
    )


def test_pure_python_repo_blocks_wrong_stack_squads_and_ignores_worktrees(
    tmp_path: Path,
) -> None:
    repo = _make_pure_python_repo(tmp_path / "py_repo")

    markers = detect_repo_stack_markers(repo)
    assert markers["python"] is True
    assert markers["godot"] is False
    assert markers["blood"] is False
    assert markers["cloudflare"] is False

    telemetry = scan_repo_stack_telemetry(repo)
    assert "godot-gdscript-squad" not in telemetry.detected_domains
    assert "blood-native-squad" not in telemetry.detected_domains
    assert "cloudflare-workers-squad" not in telemetry.detected_domains

    assert is_squad_compatible_with_repo("godot-gdscript-squad", repo) is False
    assert is_squad_compatible_with_repo("blood-native-squad", repo) is False
    assert is_squad_compatible_with_repo("cloudflare-workers-squad", repo) is False
    assert is_squad_compatible_with_repo("python-backend-squad", repo) is True

    # Even with stale persisted wrong-stack squads in .ops/specialization/squads.jsonl
    # matching scripts/** and src/**, both match_lane_to_speciated_squad and
    # resolve_squad_for_task must reject them on a pure-Python repo.
    spec_dir = repo / ".ops" / "specialization"
    spec_dir.mkdir(parents=True)
    store = SpecializationStore(spec_dir, resolve_worktree=False, auto_evolve=False, repo_root=repo)
    store.save_squads_jsonl(
        [
            _stale_squad("godot-gdscript-squad", "godot-gdscript", "godot"),
            _stale_squad("blood-native-squad", "blood-native", "blood"),
            _stale_squad("cloudflare-workers-squad", "cloudflare-workers", "cloudflare"),
        ]
    )

    for title, files in (
        ("Fix scripts hygiene check", ["scripts/check_hygiene.py"]),
        ("Fix blood bridge adapter", ["src/blood_bridge.py"]),
        ("Tune worker pool retry", ["src/worker_pool.py"]),
        ("Godot scenes doc mention", ["docs/notes.md"]),
    ):
        matched = match_lane_to_speciated_squad(
            repo,
            lane_title=title,
            lane_files=files,
            owned_globs=files,
        )
        assert matched["squad_id"] not in {
            "godot-gdscript-squad",
            "blood-native-squad",
            "cloudflare-workers-squad",
        }, f"Wrong-stack squad leaked for {title!r}: {matched['squad_id']!r}"

    resolved = resolve_squad_for_task(
        repo,
        "Fix blood bridge in scripts",
        owned_globs=("scripts/check_hygiene.py", "src/blood_bridge.py"),
    )
    assert resolved is None


def test_real_blood_godot_and_cloudflare_repos_allow_matching_squads(
    tmp_path: Path,
) -> None:
    # Blood repo
    blood_repo = tmp_path / "blood_repo"
    blood_repo.mkdir()
    (blood_repo / "package.blood").write_text('name = "demo"\n', encoding="utf-8")
    (blood_repo / "src").mkdir()
    (blood_repo / "src" / "main.blood").write_text("fn main() {}\n", encoding="utf-8")

    assert detect_repo_stack_markers(blood_repo)["blood"] is True
    assert is_squad_compatible_with_repo("blood-native-squad", blood_repo) is True
    assert is_squad_compatible_with_repo("godot-gdscript-squad", blood_repo) is False
    blood_domains = scan_repo_stack_telemetry(blood_repo).detected_domains
    assert "blood-native-squad" in blood_domains
    blood_match = match_lane_to_speciated_squad(
        blood_repo,
        lane_title="Update main Blood handler",
        lane_files=["src/main.blood"],
    )
    assert blood_match["squad_id"] == "blood-native-squad"

    # Godot repo
    godot_repo = tmp_path / "godot_repo"
    godot_repo.mkdir()
    (godot_repo / "project.godot").write_text("[application]\n", encoding="utf-8")
    (godot_repo / "scripts").mkdir()
    (godot_repo / "scripts" / "player.gd").write_text(
        "extends Node2D\n", encoding="utf-8"
    )

    assert detect_repo_stack_markers(godot_repo)["godot"] is True
    assert is_squad_compatible_with_repo("godot-gdscript-squad", godot_repo) is True
    assert is_squad_compatible_with_repo("blood-native-squad", godot_repo) is False
    godot_domains = scan_repo_stack_telemetry(godot_repo).detected_domains
    assert "godot-gdscript-squad" in godot_domains
    godot_match = match_lane_to_speciated_squad(
        godot_repo,
        lane_title="Fix player movement",
        lane_files=["scripts/player.gd"],
    )
    assert godot_match["squad_id"] == "godot-gdscript-squad"

    # Cloudflare Workers repo
    cf_repo = tmp_path / "cf_repo"
    cf_repo.mkdir()
    (cf_repo / "wrangler.toml").write_text('name = "edge-api"\n', encoding="utf-8")
    assert detect_repo_stack_markers(cf_repo)["cloudflare"] is True
    cf_domains = scan_repo_stack_telemetry(cf_repo).detected_domains
    assert "cloudflare-workers-squad" in cf_domains


def test_retire_outcome_hooks_persist_and_advance_auto_evolve_monotonically(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "ops_repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)

    counts: list[int] = []
    for i in range(1, 4):
        res = _record_active_bai_and_specialist_memory_on_retire(
            target_ops=ops_dir,
            cid=f"00000000-0000-4000-8000-00000000000{i}",
            role_val="builder",
            gear_val="medium",
            task_family="python_backend",
            overlay_ids=["builder-v1"],
            squad_id="python-backend-squad",
            hat_ids=[],
            specialist_id="builder:python",
            evidence={
                "outcome_verified": True,
                "done_sentinel_found": True,
                "done_sentinel_data": {
                    "model": "gemini-helium-medium",
                    "candidate_sha": f"sha{i}",
                },
                "first_pass_ci": True,
                "scar_count": 0,
            },
            five_state="VERIFIED_PASS",
            observation_id=f"obs-{i}",
        )
        assert res["role_outcome_recorded"] is True
        assert "role_outcome_error" not in res
        state_path = repo / AUTO_EVOLVE_STATE_REL_PATH
        state = json.loads(state_path.read_text(encoding="utf-8"))
        counts.append(int(state["outcomes_count"]))

    assert counts == [1, 2, 3]
    assert len(_read_jsonl(repo / OUTCOMES_REL_PATH)) == 3
    assert len(_read_jsonl(repo / SPECIALIZATION_OUTCOMES_REL_PATH)) == 3


def test_post_retire_hooks_persists_synchronously_without_sync_telemetry(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "sync_retire_repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)
    cid = "22222222-3333-4444-8555-666666666666"

    # Explicitly do NOT set sync_telemetry=True: default CLI retire path must
    # still persist role_outcomes.jsonl and .auto_evolve_state.json immediately.
    bus_retire._run_post_retire_hooks(
        repo_root=repo,
        ops_dir=ops_dir,
        wave_id="wire1-sync-wave",
        retired_cids=[cid],
        context={
            "active_gear": "medium",
            "level": "L3",
            "role": "builder",
            "pr_number": 9845,
            "candidate_sha": "deadbeef1234",
            "ci_passed": True,
            "merged": True,
            "outcome_verified": True,
        },
    )

    spec_outcomes = _read_jsonl(repo / SPECIALIZATION_OUTCOMES_REL_PATH)
    assert len(spec_outcomes) == 1
    assert spec_outcomes[0]["cid"] == cid

    state_path = repo / AUTO_EVOLVE_STATE_REL_PATH
    assert state_path.is_file()
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert int(state["outcomes_count"]) >= 1


def test_auto_evolve_trigger_fails_loudly_on_corrupt_state(tmp_path: Path) -> None:
    repo = tmp_path / "corrupt_repo"
    state_path = repo / AUTO_EVOLVE_STATE_REL_PATH
    state_path.parent.mkdir(parents=True)
    state_path.write_text("{not valid json", encoding="utf-8")

    with pytest.raises(RuntimeError, match="Malformed auto-evolve state"):
        auto_evolve_trigger(
            repo,
            outcome=RoleOutcomeV1(
                role_id="builder",
                verified_pass=True,
                effective=True,
            ),
        )

    # Corrupt state must also surface role_outcome_error instead of swallowing silently.
    err_res = _record_active_bai_and_specialist_memory_on_retire(
        target_ops=repo / ".ops",
        cid="99999999-0000-4000-8000-000000000001",
        role_val="builder",
        gear_val="medium",
        task_family="python_backend",
        overlay_ids=[],
        squad_id="python-backend-squad",
        hat_ids=[],
        specialist_id="builder",
        evidence={"outcome_verified": True, "done_sentinel_found": True},
        five_state="VERIFIED_PASS",
    )
    assert err_res["role_outcome_recorded"] is False
    assert "Malformed auto-evolve state" in str(err_res.get("role_outcome_error") or "")

    # Fresh repo record_role_outcome works end-to-end.
    clean_repo = tmp_path / "clean_repo"
    clean_res = record_role_outcome(
        clean_repo,
        RoleOutcomeV1(
            role_id="builder",
            verified_pass=True,
            effective=True,
            cid="clean-1",
        ),
    )
    assert clean_res["recorded"] is True
    assert clean_res["auto_evolve"]["outcomes_count"] == 1
