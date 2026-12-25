"""Wave 6C-2 end-to-end subprocess test suite for L3 topology guard & compaction trail.

Invokes `hooks/fractal_topology_guard.py` and `hooks/pcp_recovery_hook.py` via real
`subprocess.run` stdin/stdout JSON contracts (Anti-TDD Law), using `tmp_path` exclusively
for 100% public hygiene.

Covers:
  1. `hooks.json` live activation contract (`run_command`, `invoke_subagent`, Impulse-Gate)
  2. L3 normalization & L3 permissions (`edit_file`, `write_file`, `swarm add`, `invoke_subagent`)
  3. L2 `PreInvocation` reminder + non-deadlocking sidecar tracker (`nudge`, `strict`, `sniper`)
  4. Hard-block `L4+` launches across all levels (before Impulse-Gate, no commit-msg false positive)
  5. `hooks/pcp_recovery_hook.py` anchored compaction trail ring buffers, caps, and resets
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS_DIR = REPO_ROOT / "hooks"
SCRIPTS_DIR = REPO_ROOT / "scripts"
HOOKS_JSON = REPO_ROOT / "hooks.json"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import pcp_engine  # noqa: E402

EXPECTED_GUARD_CMD = "python ./hooks/fractal_topology_guard.py"
MAX_PCP_CHARS = int(getattr(pcp_engine, "MAX_PCP_CHARS", 8192))


@pytest.fixture(autouse=True)
def _isolate_hook_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate tests from machine-local configs and ambient environment variables."""
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "nonexistent_user_config.json"))
    monkeypatch.setenv("PLUGIN_ROOT", str(REPO_ROOT))
    for var in (
        "FRACTALPUS_CONFIG",
        "FRACTALPUS_GITHUB_REPO",
        "FRACTALPUS_LEVEL",
        "FRACTALPUS_OPS_RUNTIME_DIR",
        "FRACTALPUS_SHIFTS_DIR",
        "PCP_LEVEL",
        "PLUGIN_DATA",
    ):
        monkeypatch.delenv(var, raising=False)


def _run_hook_cli(
    hook_script: str,
    payload: dict[str, Any] | str,
    *,
    cwd: Path | None = None,
    env_extra: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run a hook script via subprocess stdin/stdout JSON contract and parse stdout JSON."""
    env = dict(os.environ)
    env["PLUGIN_ROOT"] = str(REPO_ROOT)
    if env_extra:
        env.update(env_extra)
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    proc = subprocess.run(
        [sys.executable, "-B", str(HOOKS_DIR / hook_script)],
        input=raw.encode("utf-8"),
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"{hook_script} exited {proc.returncode}: "
        f"stderr={proc.stderr.decode('utf-8', errors='replace')}"
    )
    out_text = proc.stdout.decode("utf-8", errors="replace").strip()
    assert out_text, f"{hook_script} produced empty stdout"
    return json.loads(out_text)


def _write_topology_config(repo: Path, topology: dict[str, Any]) -> None:
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"topology": topology}),
        encoding="utf-8",
    )


def _read_l2_state(art_dir: Path) -> dict[str, Any]:
    state_path = art_dir / "scratch" / ".topology_l2_state.json"
    assert state_path.is_file(), f"Missing L2 state sidecar at {state_path}"
    return json.loads(state_path.read_text(encoding="utf-8-sig"))


def _read_pcp_state(art_dir: Path) -> dict[str, Any]:
    state_path = art_dir / "scratch" / ".pcp_state.json"
    assert state_path.is_file(), f"Missing PCP state sidecar at {state_path}"
    return json.loads(state_path.read_text(encoding="utf-8-sig"))


def _mint_card(
    *,
    repo: Path,
    art_dir: Path,
    cid: str,
    level: str,
    role: str = "builder",
    slot: str = "wave6_e2e_slot",
    custom_pins: list[str] | None = None,
    sniper: bool | None = None,
) -> Path:
    """Mint a shift card in `art_dir/scratch/pcp_card.json` (and index) for subprocess tests."""
    pcp_engine.mint_shift_card(
        conversation_id=cid,
        level=level,
        role=role,
        slot=slot,
        parent_conversation_id="cid-parent-e2e",
        workspace_root=repo,
        artifact_dir=art_dir,
        custom_pins=custom_pins or [],
        strict_index=True,
    )
    card_path = art_dir / "scratch" / "pcp_card.json"
    if sniper is not None:
        card_data = json.loads(card_path.read_text(encoding="utf-8-sig"))
        card_data["sniper"] = sniper
        card_path.write_text(json.dumps(card_data, indent=2), encoding="utf-8")
    return card_path


def _extract_system_message(result: dict[str, Any]) -> str:
    steps = result.get("injectSteps")
    assert isinstance(steps, list) and steps, f"Expected non-empty injectSteps, got: {result}"
    msg = steps[0]["systemMessage"]["systemMessage"]
    assert isinstance(msg, str)
    return msg


# =============================================================================
# 1. hooks.json Live Activation Contract
# =============================================================================


class TestHooksJsonActivationContract:
    def test_topology_guard_matchers_command_and_timeout(self) -> None:
        cfg = json.loads(HOOKS_JSON.read_text(encoding="utf-8-sig"))
        guard = cfg["fractalpus-topology-guard"]
        assert guard.get("enabled") is True

        pre_tool_use = guard.get("PreToolUse")
        assert isinstance(pre_tool_use, list)
        by_matcher = {entry.get("matcher"): entry for entry in pre_tool_use if isinstance(entry, dict)}

        for required_matcher in ("run_command", "invoke_subagent"):
            assert required_matcher in by_matcher, (
                f"Missing matcher {required_matcher!r} in fractalpus-topology-guard.PreToolUse"
            )
            hooks = by_matcher[required_matcher].get("hooks")
            assert isinstance(hooks, list) and len(hooks) >= 1
            matching = [
                h
                for h in hooks
                if h.get("type") == "command"
                and h.get("command") == EXPECTED_GUARD_CMD
                and h.get("timeout") == 5
            ]
            assert matching, (
                f"Matcher {required_matcher!r} lacks exact cross-platform command/timeout: {hooks}"
            )

    def test_live_gh_pr_create_impulse_gate_subprocess(self, tmp_path: Path) -> None:
        repo = tmp_path / "impulse_repo"
        repo.mkdir()
        res = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": str(repo),
                "level": "L2",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "gh pr create --title test"}},
            },
            cwd=repo,
        )
        assert res.get("terminationBehavior") == ""
        msg = _extract_system_message(res)
        assert "[IMPULSE-GATE — CURE THE SOURCE]" in msg
        assert "Trigger: gh pr create" in msg
        assert "1) Original end-user outcome?" in msg
        assert "3) Does this diff cure the source" in msg


# =============================================================================
# 2. L3 Normalization & L3 Permissions (Real Subprocess E2E)
# =============================================================================


class TestL3NormalizationAndPermissions:
    @pytest.mark.parametrize(
        "raw_level",
        ["L3", "l3", "level-3", "level_3", "level3", "3"],
    )
    def test_l3_aliases_resolve_to_l3_and_grant_permissions(
        self,
        tmp_path: Path,
        raw_level: str,
    ) -> None:
        repo = tmp_path / f"l3_repo_{raw_level.replace('-', '_')}"
        repo.mkdir()
        cwd = str(repo)

        # Must NOT fail closed to L0: PreInvocation at L3 returns {} (L0 injects reminder)
        pre_inv = _run_hook_cli(
            "fractal_topology_guard.py",
            {"cwd": cwd, "level": raw_level, "invocationNum": 0},
            cwd=repo,
        )
        assert pre_inv == {}, f"Level {raw_level!r} resolved to non-L3 coordinator: {pre_inv}"

        # edit_file on source file -> allow
        edit_res = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": cwd,
                "level": raw_level,
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py")}},
            },
            cwd=repo,
        )
        assert edit_res == {"decision": "allow"}, f"{raw_level!r} edit_file denied: {edit_res}"

        # write_file on source file -> allow
        write_res = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": cwd,
                "level": raw_level,
                "toolCall": {
                    "name": "write_file",
                    "args": {"Path": str(repo / "scripts" / "helper.py"), "Content": "x = 1\n"},
                },
            },
            cwd=repo,
        )
        assert write_res == {"decision": "allow"}, f"{raw_level!r} write_file denied: {write_res}"

        # swarm{action:"add"} -> allow
        swarm_res = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": cwd,
                "level": raw_level,
                "toolCall": {"name": "swarm", "args": {"action": "add", "name": "atomic-sub"}},
            },
            cwd=repo,
        )
        assert swarm_res == {"decision": "allow"}, f"{raw_level!r} swarm add denied: {swarm_res}"

        # invoke_subagent -> allow
        sub_res = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": cwd,
                "level": raw_level,
                "toolCall": {"name": "invoke_subagent", "args": {"Role": "Verifier"}},
            },
            cwd=repo,
        )
        assert sub_res == {"decision": "allow"}, f"{raw_level!r} invoke_subagent denied: {sub_res}"

    def test_l3_shift_card_normalization_subprocess(self, tmp_path: Path) -> None:
        repo = tmp_path / "l3_card_repo"
        repo.mkdir()
        art = tmp_path / "l3_art"
        cid = "cid-wave6-l3-card"
        _mint_card(repo=repo, art_dir=art, cid=cid, level="l2", role="builder", slot="l3_slot")
        # Override card level directly to "level-3" to verify shift-card normalization path
        card_path = art / "scratch" / "pcp_card.json"
        card = json.loads(card_path.read_text(encoding="utf-8-sig"))
        card["level"] = "level-3"
        card_path.write_text(json.dumps(card, indent=2), encoding="utf-8")

        pre_inv = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": str(repo),
                "conversationId": cid,
                "artifactDirectoryPath": str(art),
                "invocationNum": 0,
            },
            cwd=repo,
        )
        assert pre_inv == {}

        edit_res = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": str(repo),
                "conversationId": cid,
                "artifactDirectoryPath": str(art),
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "main.py")}},
            },
            cwd=repo,
        )
        assert edit_res == {"decision": "allow"}


# =============================================================================
# 3. L2 PreInvocation Reminder + Non-Deadlocking Sidecar Tracker
# =============================================================================


class TestL2SidecarTrackerAndModes:
    def test_l2_pre_invocation_reminder_and_debounce(self, tmp_path: Path) -> None:
        repo = tmp_path / "l2_rem_repo"
        repo.mkdir()
        _write_topology_config(
            repo,
            {
                "l2_enforce_mode": "nudge",
                "l2_direct_edit_soft_limit": 2,
                "fanout_law": {
                    "L0": "org_bus:L1",
                    "L1": "org_bus:L2",
                    "L2": "swarm:worker|org_bus:L3",
                    "L3": "swarm:subagent",
                },
            },
        )
        art = tmp_path / "l2_rem_art"

        rem = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": str(repo),
                "level": "L2",
                "artifactDirectoryPath": str(art),
                "invocationNum": 0,
            },
            cwd=repo,
        )
        assert rem.get("terminationBehavior") == ""
        msg = _extract_system_message(rem)
        assert msg == (
            "[FRACTAL-TOPOLOGY GUARD] L2 | GREEN | "
            ">=11 files: launch-one --level L3 | 1-10 files: launch-sniper --sniper-file <f>"
        )
        assert "\n" not in msg

        pc = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": str(repo),
                "level": "L2",
                "artifactDirectoryPath": str(art),
                "invocationNum": 1,
                "postCompaction": True,
            },
            cwd=repo,
        )
        msg = _extract_system_message(pc)
        assert "\n" in msg
        assert "[FRACTAL-TOPOLOGY GUARD]" in msg
        assert "L2->L3" in msg
        assert "Mode A" in msg and "fractalpus bus launch-one --level L3" in msg
        assert "python -B scripts/org_bus.py" not in msg
        assert "Mode B" in msg and "invoke_subagent" in msg and "swarm" in msg
        assert "verifier" in msg.lower()

        next_inv = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": str(repo),
                "level": "L2",
                "artifactDirectoryPath": str(art),
                "invocationNum": 1,
            },
            cwd=repo,
        )
        assert next_inv == {}

    def test_brooks_law_one_file_sniper_escape_hatch(self, tmp_path: Path) -> None:
        repo = tmp_path / "l2_one_file_repo"
        repo.mkdir()
        _write_topology_config(repo, {"l2_enforce_mode": "nudge", "l2_direct_edit_soft_limit": 2})
        art = tmp_path / "l2_one_file_art"

        res = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": str(repo),
                "level": "L2",
                "artifactDirectoryPath": str(art),
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "only.py")}},
            },
            cwd=repo,
        )
        assert res == {"decision": "allow"}

        state = _read_l2_state(art)
        assert state["edited_files"] == ["src/only.py"]
        assert state["concern_buckets"] == ["code"]
        assert state["pending_nudge"] is False

        next_inv = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": str(repo),
                "level": "L2",
                "artifactDirectoryPath": str(art),
                "invocationNum": 1,
            },
            cwd=repo,
        )
        assert next_inv == {}

    def test_nudge_mode_multifile_and_multiconcern_non_deadlocking(self, tmp_path: Path) -> None:
        repo = tmp_path / "l2_nudge_repo"
        repo.mkdir()
        _write_topology_config(repo, {"l2_enforce_mode": "nudge", "l2_direct_edit_soft_limit": 2})
        art = tmp_path / "l2_nudge_art"
        cwd = str(repo)

        # Edit 1: code
        r1 = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": cwd,
                "level": "L2",
                "artifactDirectoryPath": str(art),
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "scripts" / "core.py")}},
            },
            cwd=repo,
        )
        assert r1 == {"decision": "allow"}

        # Edit 2: tests (2 files & 2 concerns: code + tests) -> still allow, sets pending_nudge
        r2 = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": cwd,
                "level": "L2",
                "artifactDirectoryPath": str(art),
                "toolCall": {"name": "write_file", "args": {"Path": str(repo / "tests" / "test_core.py")}},
            },
            cwd=repo,
        )
        assert r2 == {"decision": "allow"}

        state = _read_l2_state(art)
        assert state["pending_nudge"] is True
        assert state["edited_files"] == ["scripts/core.py", "tests/test_core.py"]
        assert sorted(state["concern_buckets"]) == ["code", "tests"]

        # Next PreInvocation injects L2->L3 nudge with Mode A, Mode B, and verifier reminder
        nudge = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": cwd,
                "level": "L2",
                "artifactDirectoryPath": str(art),
                "invocationNum": 1,
            },
            cwd=repo,
        )
        assert nudge.get("terminationBehavior") == ""
        msg = _extract_system_message(nudge)
        assert "[FRACTAL-TOPOLOGY L2->L3 NUDGE]" in msg
        assert "Mode A" in msg and "--level L3" in msg
        assert "Mode B" in msg and "invoke_subagent" in msg and "swarm" in msg
        assert "verifier" in msg.lower()

        # Subsequent PreInvocation debounces back to {}
        assert _read_l2_state(art)["pending_nudge"] is False
        debounced = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": cwd,
                "level": "L2",
                "artifactDirectoryPath": str(art),
                "invocationNum": 2,
            },
            cwd=repo,
        )
        assert debounced == {}

        # Also verify multi-concern triggers nudge even when soft_limit > 2
        repo_mc = tmp_path / "l2_multiconcern_repo"
        repo_mc.mkdir()
        _write_topology_config(repo_mc, {"l2_enforce_mode": "nudge", "l2_direct_edit_soft_limit": 5})
        art_mc = tmp_path / "l2_mc_art"
        for rel in ("src/a.py", "tests/test_a.py"):
            res = _run_hook_cli(
                "fractal_topology_guard.py",
                {
                    "cwd": str(repo_mc),
                    "level": "L2",
                    "artifactDirectoryPath": str(art_mc),
                    "toolCall": {"name": "edit_file", "args": {"Path": str(repo_mc / rel)}},
                },
                cwd=repo_mc,
            )
            assert res == {"decision": "allow"}
        mc_state = _read_l2_state(art_mc)
        assert mc_state["pending_nudge"] is True
        assert sorted(mc_state["concern_buckets"]) == ["code", "tests"]

    @pytest.mark.parametrize(
        "delegation_call,expected_verifier,unlocks_strict",
        [
            (
                {"name": "invoke_subagent", "args": {"Role": "Independent Skeptic"}},
                False,
                False,
            ),
            (
                {
                    "name": "run_command",
                    "args": {"CommandLine": "python -B scripts/org_bus.py launch-one --level L3 --role builder"},
                },
                False,
                True,
            ),
            (
                {
                    "name": "run_command",
                    "args": {"CommandLine": "python -B scripts/org_bus.py launch-one --level L3 --role verifier"},
                },
                True,
                True,
            ),
        ],
    )
    def test_strict_mode_blocks_until_delegation_and_tracks_verifier(
        self,
        tmp_path: Path,
        delegation_call: dict[str, Any],
        expected_verifier: bool,
        unlocks_strict: bool,
    ) -> None:
        repo = tmp_path / "l2_strict_repo"
        repo.mkdir()
        _write_topology_config(repo, {"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 2})
        art = tmp_path / "l2_strict_art"
        cwd = str(repo)

        # 1st file edit allowed
        r1 = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": cwd,
                "level": "L2",
                "artifactDirectoryPath": str(art),
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "one.py")}},
            },
            cwd=repo,
        )
        assert r1 == {"decision": "allow"}

        # 2nd file edit DENIED in strict mode
        r2 = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": cwd,
                "level": "L2",
                "artifactDirectoryPath": str(art),
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "two.py")}},
            },
            cwd=repo,
        )
        assert r2.get("decision") == "deny"
        assert "STRICT L2->L3 BLOCK" in r2.get("reason", "")

        # In strict mode, ONLY org_bus launch-one --level L3 unlocks l3_delegations
        # (invoke_subagent without disallowed TypeName is allowed but does not unlock).
        r_del = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": cwd,
                "level": "L2",
                "artifactDirectoryPath": str(art),
                "toolCall": delegation_call,
            },
            cwd=repo,
        )
        assert r_del == {"decision": "allow"}

        state_after_del = _read_l2_state(art)
        assert state_after_del["l3_delegations"] == (1 if unlocks_strict else 0)
        assert state_after_del["verifier_spawned"] is expected_verifier

        # Subsequent edit is unlocked ONLY by org_bus --level L3 launch in strict mode
        r3 = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": cwd,
                "level": "L2",
                "artifactDirectoryPath": str(art),
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "two.py")}},
            },
            cwd=repo,
        )
        if unlocks_strict:
            assert r3 == {"decision": "allow"}
        else:
            assert r3.get("decision") == "deny"
            assert "STRICT L2->L3 BLOCK" in r3.get("reason", "")

    def test_nudge_mode_counts_invoke_subagent_as_delegation_and_verifier(self, tmp_path: Path) -> None:
        repo = tmp_path / "l2_nudge_sub_repo"
        repo.mkdir()
        _write_topology_config(repo, {"l2_enforce_mode": "nudge", "l2_direct_edit_soft_limit": 2})
        art = tmp_path / "l2_nudge_sub_art"
        r_del = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": str(repo),
                "level": "L2",
                "artifactDirectoryPath": str(art),
                "toolCall": {"name": "invoke_subagent", "args": {"Role": "Independent Skeptic"}},
            },
            cwd=repo,
        )
        assert r_del == {"decision": "allow"}
        state = _read_l2_state(art)
        assert state["l3_delegations"] == 1
        assert state["verifier_spawned"] is True

    def test_strict_mode_denies_l2_native_swarm_add(self, tmp_path: Path) -> None:
        repo = tmp_path / "l2_strict_swarm_repo"
        repo.mkdir()
        _write_topology_config(repo, {"l2_enforce_mode": "strict"})
        art = tmp_path / "l2_strict_swarm_art"
        res = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": str(repo),
                "level": "L2",
                "artifactDirectoryPath": str(art),
                "toolCall": {"name": "swarm", "args": {"action": "add", "name": "l3-verifier"}},
            },
            cwd=repo,
        )
        assert res.get("decision") == "deny"
        assert "fractalpus bus launch-one --level L3" in res.get("reason", "")
        assert "--auto-role-layer" in res.get("reason", "")

    def test_shift_card_sniper_true_allows_two_files_without_nudge_or_block(self, tmp_path: Path) -> None:
        # Test under BOTH nudge and strict modes using a real shift card on disk
        for mode in ("nudge", "strict"):
            repo = tmp_path / f"sniper_{mode}_repo"
            repo.mkdir()
            _write_topology_config(repo, {"l2_enforce_mode": mode, "l2_direct_edit_soft_limit": 2})
            art = tmp_path / f"sniper_{mode}_art"
            cid = f"cid-sniper-{mode}"
            _mint_card(
                repo=repo,
                art_dir=art,
                cid=cid,
                level="l2",
                role="builder",
                slot=f"sniper_{mode}",
                sniper=True,
            )

            for fname in ("src/s1.py", "src/s2.py", "src/s3.py"):
                res = _run_hook_cli(
                    "fractal_topology_guard.py",
                    {
                        "cwd": str(repo),
                        "conversationId": cid,
                        "artifactDirectoryPath": str(art),
                        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / fname)}},
                    },
                    cwd=repo,
                )
                assert res == {"decision": "allow"}, f"{mode} blocked sniper {fname}: {res}"

            assert _read_l2_state(art)["pending_nudge"] is False
            pre = _run_hook_cli(
                "fractal_topology_guard.py",
                {
                    "cwd": str(repo),
                    "conversationId": cid,
                    "artifactDirectoryPath": str(art),
                    "invocationNum": 1,
                },
                cwd=repo,
            )
            assert pre == {}

            # 4th file exceeds W12-1 sniper 3-file cap (HARD BLOCK in both strict and nudge modes)
            r4 = _run_hook_cli(
                "fractal_topology_guard.py",
                {
                    "cwd": str(repo),
                    "conversationId": cid,
                    "artifactDirectoryPath": str(art),
                    "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "s4.py")}},
                },
                cwd=repo,
            )
            assert r4.get("decision") == "deny"


# =============================================================================
# 4. Hard-Block L4+ Launches (Real Subprocess E2E)
# =============================================================================


class TestHardBlockL4Plus:
    @pytest.mark.parametrize("level", ["L0", "L1", "L2", "L3", "worker"])
    @pytest.mark.parametrize(
        "cmd",
        [
            "python -B scripts/org_bus.py launch-one --level L4 --role builder",
            "fractalpus bus launch-one --level L4 --slot deep",
            "python -B scripts/org_bus.py launch-one --level level-5 --role builder",
            "python -B scripts/org_bus.py launch-one --level L4 --role builder; gh pr create --title x",
        ],
    )
    def test_l4_plus_launches_hard_blocked_before_impulse_gate(
        self,
        tmp_path: Path,
        level: str,
        cmd: str,
    ) -> None:
        repo = tmp_path / "l4_block_repo"
        repo.mkdir(exist_ok=True)

        res = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": str(repo),
                "level": level,
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
            },
            cwd=repo,
        )
        assert res.get("decision") == "deny", f"{level} allowed {cmd!r}: {res}"
        assert "injectSteps" not in res
        assert "HARD BLOCK: Depth > L3 (L4+) is forbidden" in res.get("reason", "")

    @pytest.mark.parametrize("level", ["L0", "L2", "L3"])
    def test_non_exec_commit_message_mentioning_l4_not_false_positive(
        self,
        tmp_path: Path,
        level: str,
    ) -> None:
        repo = tmp_path / "l4_non_exec_repo"
        repo.mkdir(exist_ok=True)

        for cmd in (
            'git commit -m "block --level L4"',
            'git commit -m "org_bus.py launch-one --level L4 guard"',
            'echo "fractalpus bus launch-one --level L4"',
        ):
            res = _run_hook_cli(
                "fractal_topology_guard.py",
                {
                    "cwd": str(repo),
                    "level": level,
                    "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                },
                cwd=repo,
            )
            if level == "L0" and cmd.startswith("git commit"):
                injected = json.dumps(res.get("injectSteps") or [])
                assert "[L0-OPS GUARD]" in injected, f"Expected [L0-OPS GUARD], got: {res}"
                assert "L4" not in injected, f"Unexpected L4 hard-block in {cmd!r}: {res}"
            else:
                assert res == {"decision": "allow"}, f"{level} false-positive blocked {cmd!r}: {res}"


# =============================================================================
# 5. hooks/pcp_recovery_hook.py Anchored Compaction Trail Ring Buffers (E2E)
# =============================================================================


class TestPcpRecoveryAnchoredCompactionTrail:
    def test_compaction_trail_ring_buffers_caps_rotation_and_reset(self, tmp_path: Path) -> None:
        repo = tmp_path / "pcp_trail_repo"
        (repo / ".ops" / "pcp").mkdir(parents=True)
        art = tmp_path / "pcp_trail_art"
        tr = tmp_path / "transcript.jsonl"
        cid = "cid-wave6-pcp-trail"

        _mint_card(
            repo=repo,
            art_dir=art,
            cid=cid,
            level="l2",
            role="builder",
            slot="l2_trail_e2e",
            custom_pins=["Verify anchored compaction trail"],
        )

        # Build synthetic transcript:
        # - 18 distinct edited files (write_to_file + re-edit mod_00 via apply_patch)
        # - 7 commands: 6 non-zero exit codes (1, 2, 3, 5, 6, 7) + 1 zero exit (rc=0 at i=3)
        tool_calls: list[dict[str, Any]] = []
        for i in range(18):
            raw_path = r".\src\mod_00.py" if i == 0 else f"src/mod_{i:02d}.py"
            tool_calls.append({"name": "write_to_file", "args": {"Path": raw_path}})
        tool_calls.append(
            {
                "name": "apply_patch",
                "args": {"patch": "*** Begin Patch\n*** Update File: src/mod_00.py\n*** End Patch"},
            }
        )

        exit_codes: list[int] = []
        for i in range(7):
            cmd = f"pytest tests/test_trail_{i:02d}.py -k case_{i:02d}"
            tool_calls.append({"name": "run_command", "args": {"CommandLine": cmd}})
            exit_codes.append(0 if i == 3 else (i + 1))

        records: list[dict[str, Any]] = [
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "tool_calls": tool_calls,
            }
        ]
        for step_idx, ec in enumerate(exit_codes, start=2):
            records.append(
                {"step_index": step_idx, "source": "MODEL", "type": "GENERIC", "exit_code": ec}
            )
        records.append(
            {
                "step_index": 20,
                "source": "SYSTEM",
                "type": "CHECKPOINT",
                "status": "DONE",
                "content": "checkpoint-1",
            }
        )
        tr.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

        base_payload = {
            "conversationId": cid,
            "transcriptPath": str(tr),
            "artifactDirectoryPath": str(art),
            "cwd": str(repo),
            "invocationNum": 0,
            "initialNumSteps": 21,
        }

        # --- CHECKPOINT #1 via real subprocess ---
        res1 = _run_hook_cli("pcp_recovery_hook.py", base_payload, cwd=repo)
        assert res1.get("terminationBehavior") == ""
        msg1 = _extract_system_message(res1)

        assert "## Anchored Compaction Trail" in msg1
        assert "src/mod_00.py" in msg1
        assert "rc=7" in msg1
        assert "test_trail_06.py" in msg1
        assert "test_trail_03.py" not in msg1  # zero-exit command must NOT enter failures
        assert len(msg1) <= MAX_PCP_CHARS, f"CP#1 exceeded MAX_PCP_CHARS: {len(msg1)} > {MAX_PCP_CHARS}"

        trail_section = msg1[msg1.index("## Anchored Compaction Trail") :]
        assert len(trail_section) < 800, f"Compaction trail >= 800 chars: {len(trail_section)}"

        state1 = _read_pcp_state(art)
        expected_touched = [f"src/mod_{i:02d}.py" for i in range(4, 18)] + ["src/mod_00.py"]
        touched = state1["touched_files"]
        assert len(touched) == len(expected_touched), touched
        assert touched[-1] == "src/mod_00.py", touched  # re-edited via apply_patch -> MRU tail
        assert len(set(touched)) == len(touched)  # strictly deduped
        assert "src/mod_01.py" not in touched
        assert "src/mod_03.py" not in touched
        assert "src/mod_04.py" in touched

        expected_nonzero = [ec for ec in exit_codes if ec != 0][-5:]
        failures = state1["recent_failures"]
        assert len(failures) == len(expected_nonzero), failures
        assert [f["exit_code"] for f in failures] == expected_nonzero, failures
        assert all(f["exit_code"] != 0 for f in failures)
        assert all("test_trail_03.py" not in f["cmd"] for f in failures)

        # Debounce check after CP#1
        assert _run_hook_cli("pcp_recovery_hook.py", dict(base_payload, invocationNum=1), cwd=repo) == {}

        # --- CHECKPOINT #2 with oversized custom pins & project overlay ---
        (repo / ".ops" / "pcp" / "project.md").write_text(
            "## Oversized Project Overlay\n" + ("P" * 10000) + "\n",
            encoding="utf-8",
        )
        oversized_pins = [f"PIN-{i:02d} " + ("Z" * 380) for i in range(10)]
        card_path = art / "scratch" / "pcp_card.json"
        card_data = json.loads(card_path.read_text(encoding="utf-8-sig"))
        card_data["custom_pins"] = oversized_pins
        card_path.write_text(json.dumps(card_data, indent=2), encoding="utf-8")

        with tr.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "step_index": 40,
                        "source": "SYSTEM",
                        "type": "CHECKPOINT",
                        "status": "DONE",
                        "content": "checkpoint-2",
                    }
                )
                + "\n"
            )

        res2 = _run_hook_cli(
            "pcp_recovery_hook.py",
            dict(base_payload, invocationNum=0, initialNumSteps=41),
            cwd=repo,
        )
        msg2 = _extract_system_message(res2)
        assert len(msg2) <= MAX_PCP_CHARS, f"CP#2 exceeded MAX_PCP_CHARS: {len(msg2)} > {MAX_PCP_CHARS}"
        assert "[SHIFT_ROTATION_TRIGGER]" in msg2
        assert "## Anchored Compaction Trail" in msg2

        # --- Truncate & replace transcript -> ring buffers reset cleanly ---
        tr.write_text(
            json.dumps(
                {
                    "step_index": 5,
                    "source": "SYSTEM",
                    "type": "CHECKPOINT",
                    "status": "DONE",
                    "content": "fresh-transcript",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        res_reset = _run_hook_cli(
            "pcp_recovery_hook.py",
            dict(base_payload, invocationNum=0, initialNumSteps=6),
            cwd=repo,
        )
        msg_reset = _extract_system_message(res_reset)
        assert "## Anchored Compaction Trail" not in msg_reset

        state_reset = _read_pcp_state(art)
        assert state_reset["touched_files"] == []
        assert state_reset["recent_failures"] == []
