"""Behavioral E2E contract tests for real-computer, skill_ops, and stack SmartScript packs."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.smartscripts import real_computer_pack_library as rc_lib
from fractalpus.smartscripts import skill_ops_packs as ops_lib
from fractalpus.smartscripts import stack_packs as stack_lib
from fractalpus.smartscripts.compiler import SmartScriptStep

# ---------------------------------------------------------------------------
# 1. Canon Law 1 & Real-Computer Pack Library Contracts
# ---------------------------------------------------------------------------


def test_builtin_real_computer_packs_pass_canon_law_1() -> None:
    assert len(rc_lib.REAL_COMPUTER_PACK_IDS) >= 1
    for skill_id in rc_lib.REAL_COMPUTER_PACK_IDS:
        spec = rc_lib.REAL_COMPUTER_PACK_SPECS[skill_id]
        pure, violations = rc_lib.validate_canon_law_1_step_purity(spec.steps)
        assert pure is True, f"{skill_id} violated Canon Law 1: {violations}"
        for step in spec.steps:
            assert step.params.get("input_mode") == "hardware_input"


@pytest.mark.parametrize(
    "forbidden_fragment",
    [
        "blender --background scene.blend",
        "tool --python build.py",
        "import bpy",
        "fluidsynth out.sf2",
        "reaper -renderproject foo.rpp",
        "urllib.request.urlopen",
        "curl https://example.com",
        "Runtime.evaluate('1+1')",
        "WM_SETTEXT",
        "osc://127.0.0.1:9000",
        "rpc_bypass_call",
        "private_rpc_exec",
    ],
)
def test_canon_law_1_rejects_hollowing_shortcuts(forbidden_fragment: str) -> None:
    step = SmartScriptStep(
        step_index=0,
        step_kind="desktop",
        modality="desktop",
        action="click",
        params={"input_mode": "hardware_input", "note": forbidden_fragment},
        expected_exit_code=0,
    )
    pure, violations = rc_lib.validate_canon_law_1_step_purity([step])
    assert pure is False
    assert any("forbidden Canon Law 1 hollowing shortcut" in v for v in violations)


def test_canon_law_1_rejects_ui_step_missing_hardware_input_mode() -> None:
    step = {
        "step_index": 0,
        "step_kind": "browser",
        "modality": "browser",
        "action": "click",
        "params": {"control": "submit_button"},
    }
    pure, violations = rc_lib.validate_canon_law_1_step_purity([step])
    assert pure is False
    assert any("missing input_mode='hardware_input'" in v for v in violations)


def test_canon_law_1_rejects_non_finite_params() -> None:
    step = {
        "step_index": 0,
        "step_kind": "desktop",
        "modality": "desktop",
        "action": "click",
        "params": {"input_mode": "hardware_input", "x": math.nan},
    }
    pure, violations = rc_lib.validate_canon_law_1_step_purity([step])
    assert pure is False
    assert any("non-finite numeric value" in v for v in violations)


def test_scrub_pack_payload_redacts_secrets_and_home_paths() -> None:
    win_home = "C:" + "\\Users\\sample_user\\docs\\file.txt"
    posix_home = "/home" + "/sample_user/docs/file.txt"
    mac_home = "/Users" + "/sample_user/docs/file.txt"
    syn_openai = "sk-" + "1234567890abcdef"
    syn_gh = "ghp_" + "1234567890abcdef"
    syn_bearer = "Bearer " + "abcdef1234567890"
    syn_kv = "api_key" + "=supersecretvalue"
    payload = {
        "openai": syn_openai,
        "github": syn_gh,
        "auth": syn_bearer,
        "kv": syn_kv,
        "win_path": win_home,
        "posix_path": posix_home,
        "mac_path": mac_home,
    }
    scrubbed = rc_lib.scrub_pack_payload(payload)
    assert scrubbed["openai"] == "<REDACTED_SECRET>"
    assert scrubbed["github"] == "<REDACTED_SECRET>"
    assert scrubbed["auth"] == "<REDACTED_SECRET>"
    assert scrubbed["kv"] == "<REDACTED_SECRET>"
    assert "sample_user" not in scrubbed["win_path"]
    assert "sample_user" not in scrubbed["posix_path"]
    assert "sample_user" not in scrubbed["mac_path"]


def test_compute_pack_seal_sha256_is_deterministic_across_key_order() -> None:
    a = {"b": 2, "a": 1, "nested": {"y": 2, "x": 1}}
    b = {"nested": {"x": 1, "y": 2}, "a": 1, "b": 2}
    assert rc_lib.compute_pack_seal_sha256(a) == rc_lib.compute_pack_seal_sha256(b)


def test_materialize_and_verify_real_computer_packs_idempotent(tmp_path: Path) -> None:
    store = tmp_path / "smartscripts"
    first = rc_lib.materialize_real_computer_packs(store)
    assert first["materialized"] == list(rc_lib.REAL_COMPUTER_PACK_IDS)
    assert first["skipped"] == []

    for skill_id in rc_lib.REAL_COMPUTER_PACK_IDS:
        manifest_path = store / skill_id / "v1.manifest.json"
        script_path = store / skill_id / "v1_script.py"
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        ok, reason = rc_lib.verify_sealed_pack_manifest(payload, script_path=script_path)
        assert ok is True, f"{skill_id} failed verification: {reason}"

    second = rc_lib.materialize_real_computer_packs(store)
    assert second["materialized"] == []
    assert second["refreshed"] == []
    assert second["skipped"] == list(rc_lib.REAL_COMPUTER_PACK_IDS)

    # Tampered manifest must fail closed.
    target = store / rc_lib.REAL_COMPUTER_PACK_IDS[0] / "v1.manifest.json"
    tampered = json.loads(target.read_text(encoding="utf-8"))
    tampered["workflow_name"] = "Tampered Workflow"
    ok, reason = rc_lib.verify_sealed_pack_manifest(tampered)
    assert ok is False
    assert "mismatch" in reason


def test_real_computer_pack_library_fails_closed_on_malformed_inputs(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        rc_lib.build_real_computer_pack_manifest("unknown-pack")
    with pytest.raises(ValueError):
        rc_lib.build_real_computer_pack_manifest("", version=1)
    with pytest.raises(ValueError):
        rc_lib.build_real_computer_pack_manifest(rc_lib.REAL_COMPUTER_PACK_IDS[0], version=0)
    with pytest.raises(ValueError):
        rc_lib.materialize_real_computer_packs("   ")
    with pytest.raises(TypeError):
        rc_lib.materialize_real_computer_packs(tmp_path, overwrite="yes")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        rc_lib.materialize_real_computer_packs(tmp_path, skill_ids="not-a-list")


# ---------------------------------------------------------------------------
# 2. Skill Ops Packs Contracts
# ---------------------------------------------------------------------------


def test_skill_ops_deterministic_ordering_and_deepcopy() -> None:
    specs_1 = ops_lib.list_skill_ops_pack_specs()
    specs_2 = ops_lib.list_skill_ops_pack_specs()
    assert [s["id"] for s in specs_1] == list(ops_lib.SKILL_OPS_SMARTSCRIPT_IDS)
    assert [s["id"] for s in specs_2] == list(ops_lib.SKILL_OPS_SMARTSCRIPT_IDS)
    specs_1[0]["description"] = "mutated"
    assert ops_lib.list_skill_ops_pack_specs()[0]["description"] != "mutated"
    for sid in ops_lib.SKILL_OPS_SMARTSCRIPT_IDS:
        assert callable(ops_lib.SKILL_OPS_DISPATCH.get(sid))


def test_skill_ops_runners_behave_deterministically(tmp_path: Path) -> None:
    def fake_runner(argv: list[str], *, cwd: Path) -> tuple[int, str, str]:
        if "worktree" in argv:
            return 0, "worktree /fake\n", ""
        if "status" in argv:
            return 0, "", ""
        if "rev-parse" in argv:
            return 0, "abc1234\n", ""
        if "branch" in argv:
            return 0, "feat/test\n", ""
        return 0, "doctor ok\n", ""

    # setup-and-heal fails closed on malformed JSON config
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    (ops_dir / "fractalpus.json").write_text("{bad json", encoding="utf-8")
    res_bad = ops_lib.run_setup_and_heal(repo_root=tmp_path, runner=fake_runner)
    assert res_bad["ok"] is False
    assert res_bad["config"]["ok"] is False

    (ops_dir / "fractalpus.json").write_text('{"ok": true}', encoding="utf-8")
    res_ok = ops_lib.run_setup_and_heal(repo_root=tmp_path, runner=fake_runner)
    assert res_ok["ok"] is True

    res_upd = ops_lib.run_update_and_verify(repo_root=tmp_path, runner=fake_runner)
    assert res_upd["ok"] is True
    assert res_upd["git"]["branch"] == "feat/test"

    res_exo = ops_lib.run_exorcise_fast(repo_root=tmp_path, runner=fake_runner)
    assert res_exo["ok"] is True
    assert res_exo["worktree_count"] == 1

    # feedback-collect flags secret-bearing drafts
    fb_dir = ops_dir / "feedback"
    fb_dir.mkdir()
    syn_secret = "sk-" + "1234567890abcdef"
    (fb_dir / "draft.md").write_text(f"leaked {syn_secret}\n", encoding="utf-8")
    res_fb = ops_lib.run_feedback_collect(repo_root=tmp_path, runner=fake_runner)
    assert res_fb["ok"] is False
    assert res_fb["secret_flagged_drafts"] == ["draft.md"]


# ---------------------------------------------------------------------------
# 3. Stack Packs Contracts
# ---------------------------------------------------------------------------


def test_detect_repo_stacks_order_and_validation(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (tmp_path / "Cargo.toml").write_text("[package]\nname='x'\n", encoding="utf-8")
    (tmp_path / "project.godot").write_text("config_version=5\n", encoding="utf-8")

    detected = stack_lib.detect_repo_stacks(tmp_path)
    assert detected == [s for s in stack_lib.CANONICAL_STACK_ORDER if s in detected]
    assert "python" in detected
    assert "rust" in detected
    assert "godot" in detected

    with pytest.raises(ValueError):
        stack_lib.detect_repo_stacks("")


def test_execute_stack_pack_dry_run_and_fail_closed(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (tmp_path / "mod.py").write_text("x = 1\n", encoding="utf-8")

    res = stack_lib.execute_stack_pack("stack-python-verify", tmp_path, dry_run=True)
    assert res["ok"] is True
    assert res["status"] == "dry_run"

    bad_skill = stack_lib.execute_stack_pack("nonexistent", tmp_path)
    assert bad_skill["ok"] is False
    assert bad_skill["status"] == "unknown_skill_id"

    bad_root = stack_lib.execute_stack_pack("stack-python-verify", tmp_path / "missing")
    assert bad_root["ok"] is False
    assert bad_root["status"] == "invalid_repo_root"

    bad_flag = stack_lib.execute_stack_pack(
        "stack-python-verify",
        tmp_path,
        dry_run="yes",  # type: ignore[arg-type]
    )
    assert bad_flag["ok"] is False
    assert bad_flag["status"] == "invalid_flag"


def test_materialize_stack_packs_idempotent(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    store = tmp_path / "store"
    first = stack_lib.materialize_stack_packs(tmp_path, store_dir=store, stacks=["python"])
    assert first["materialized"] == ["stack-python-verify"]

    second = stack_lib.materialize_stack_packs(tmp_path, store_dir=store, stacks=["python"])
    assert second["materialized"] == []
    assert second["refreshed"] == []
    assert second["skipped"] == ["stack-python-verify"]


# ---------------------------------------------------------------------------
# 4. Zero Invented Concurrency Caps
# ---------------------------------------------------------------------------


def test_owned_pack_modules_have_no_invented_concurrency_caps() -> None:
    banned_tokens = ("HARD_CAP_", "MAX_WORKERS", "MAX_TABS", "clamp_concurrency")
    for mod in (rc_lib, ops_lib, stack_lib):
        source = Path(mod.__file__).read_text(encoding="utf-8")
        for token in banned_tokens:
            assert token not in source, f"{mod.__name__} contains invented cap token {token}"
