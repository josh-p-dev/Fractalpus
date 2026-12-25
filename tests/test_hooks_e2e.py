"""End-to-end test suite for all four Fractalpus runtime hooks.

Covers both in-process module APIs and real subprocess stdin/stdout JSON hook
invocation across:
  1. hooks/fractal_topology_guard.py
  2. hooks/guard_universal_safety.py
  3. hooks/pcp_recovery_hook.py
  4. hooks/shift_staleness_guard.py

Public repo hygiene: all synthetic secrets and OS-specific path samples are
constructed dynamically at runtime so static scanners never flag this file.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
HOOKS_DIR = REPO_ROOT / "hooks"

for _p in (str(SCRIPTS_DIR), str(HOOKS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import fractal_topology_guard  # noqa: E402
import guard_universal_safety  # noqa: E402
import pcp_engine  # noqa: E402
import pcp_recovery_hook  # noqa: E402
import shift_staleness_guard  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_hook_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate tests from machine-local user configs and ambient env overrides."""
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
    raw_bytes_prefix: bytes = b"",
) -> tuple[subprocess.CompletedProcess[bytes], dict[str, Any]]:
    """Invoke a hook script via subprocess stdin/stdout JSON contract."""
    env = dict(os.environ)
    env["PLUGIN_ROOT"] = str(REPO_ROOT)
    if env_extra:
        env.update(env_extra)
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    inp = raw_bytes_prefix + raw.encode("utf-8")
    proc = subprocess.run(
        [sys.executable, "-B", str(HOOKS_DIR / hook_script)],
        input=inp,
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, f"{hook_script} failed: stderr={proc.stderr.decode(errors='replace')}"
    out_text = proc.stdout.decode("utf-8", errors="replace").strip()
    assert out_text, f"{hook_script} emitted empty stdout"
    return proc, json.loads(out_text)


def _run_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "Test User")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.invalid")
    env.setdefault("GIT_COMMITTER_NAME", "Test User")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.invalid")
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        capture_output=True,
        text=True,
        check=check,
    )


def _init_git_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _run_git(repo, "init", "-b", "main")
    _run_git(repo, "config", "user.name", "Test User")
    _run_git(repo, "config", "user.email", "test@example.invalid")
    return repo


def _synthetic_secret(kind: str) -> str:
    """Dynamically construct synthetic secret-like strings for scanner tests."""
    if kind == "openai":
        return "sk" + "-" + ("A1b2" * 6)
    if kind == "github":
        return "ghp" + "_" + ("a" * 36)
    if kind == "google":
        return "AIza" + "Sy" + ("B1c2d3e4f5g" * 3)
    if kind == "hf":
        return "hf" + "_" + ("z" * 24)
    if kind == "private_key":
        return "-----" + "BEGIN RSA " + "PRIVATE KEY" + "-----"
    raise ValueError(f"Unknown synthetic secret kind: {kind}")


# =============================================================================
# 1. hooks/fractal_topology_guard.py
# =============================================================================


class TestFractalTopologyGuard:
    def test_apply_patch_multifile_allow_and_deny(self, tmp_path: Path) -> None:
        repo = tmp_path / "patch_repo"
        repo.mkdir()
        cwd = str(repo)

        allow_patch = "\n".join([
            "*** Begin Patch",
            "*** Add File: .ops/CURRENT.md",
            "+# Board",
            "*** Update File: work/deliverable.md",
            "+summary",
            "*** Update File: shifts/SHIFT_HANDOFF.json",
            "+{}",
            "*** Delete File: work/DONE.json",
            "*** Add File: briefs/l2_task_brief.md",
            "+# Brief",
            "*** End Patch",
        ])
        for lvl in ("L0", "L1"):
            res = fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": lvl,
                "toolCall": {"name": "apply_patch", "args": {"patch": allow_patch}},
            })
            assert res == {"decision": "allow"}, f"{lvl} metadata patch rejected: {res}"

        # Even 1 code file mixed with allowed coordinator metadata paths triggers deny
        mixed_patch = "\n".join([
            "*** Begin Patch",
            "*** Update File: .ops/CURRENT.md",
            "+ok",
            "*** Update File: src/engine.py",
            "+x = 1",
            "*** Add File: work/deliverable.md",
            "+done",
            "*** End Patch",
        ])
        res_ag = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L0",
            "toolCall": {"name": "apply_patch", "args": {"content": mixed_patch}},
        })
        assert res_ag["decision"] == "deny"
        assert "src/engine.py" in res_ag["reason"]
        assert "fractalpus bus launch-one --level L1" in res_ag["reason"]

        # Move to: destination pointing at code file must also be denied
        move_patch = "\n".join([
            "*** Begin Patch",
            "*** Update File: .ops/draft.md",
            "*** Move to: pkg/renamed.py",
            "*** End Patch",
        ])
        res_mv = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L1",
            "tool_name": "apply_patch",
            "tool_input": {"input": move_patch},
        })
        assert res_mv["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "pkg/renamed.py" in res_mv["hookSpecificOutput"]["permissionDecisionReason"]
        assert "fractalpus bus launch-one --level L2" in res_mv["hookSpecificOutput"]["permissionDecisionReason"]

        # Empty or headerless apply_patch fails closed (deny) at L0/L1 (P1-B1)
        res_empty = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L0",
            "toolCall": {"name": "apply_patch", "args": {"patch": "*** Begin Patch\n*** End Patch"}},
        })
        assert res_empty["decision"] == "deny"
        assert "missing target path" in res_empty["reason"]

    def test_swarm_actions_across_levels(self, tmp_path: Path) -> None:
        repo = tmp_path / "swarm_repo"
        repo.mkdir()
        cwd = str(repo)

        l0_roles = "<chief_of_staff|researcher|architect|builder|coordinator|verifier|integrator|skeptic>"
        l1_roles = "<chief_of_staff|researcher|architect|builder|verifier|integrator|skeptic>"
        for lvl, target, roles in (("L0", "L1", l0_roles), ("L1", "L2", l1_roles)):
            expected_cmd = f"fractalpus bus launch-one --level {target} --role {roles} --auto-role-layer"
            for tool_name in ("swarm", "default_api:swarm", "tools/swarm", "mcp_swarm"):
                deny = fractal_topology_guard.handle_payload({
                    "cwd": cwd,
                    "level": lvl,
                    "toolCall": {"name": tool_name, "args": {"action": " ADD ", "name": "worker-1"}},
                })
                assert deny["decision"] == "deny", f"{lvl} {tool_name}: {deny}"
                assert expected_cmd in deny["reason"], deny["reason"]

            # Codex tool_name/tool_input and generic tool/input formats
            cx_deny = fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": lvl,
                "tool_name": "default_api:swarm",
                "tool_input": {"action": "Add", "name": "cx-worker"},
            })
            assert cx_deny["hookSpecificOutput"]["permissionDecision"] == "deny"
            assert expected_cmd in cx_deny["hookSpecificOutput"]["permissionDecisionReason"]

            # Empty tool_input dict must not shadow a populated generic input dict
            shadow_deny = fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": lvl,
                "tool_name": "tools/swarm",
                "tool_input": {},
                "input": {"action": "add", "name": "shadow-worker"},
            })
            assert shadow_deny["hookSpecificOutput"]["permissionDecision"] == "deny"
            assert expected_cmd in shadow_deny["hookSpecificOutput"]["permissionDecisionReason"]

            for action in ("status", "kill", "model", "title", "models"):
                ok = fractal_topology_guard.handle_payload({
                    "cwd": cwd,
                    "level": lvl,
                    "toolCall": {"name": "swarm", "args": {"action": action}},
                })
                assert ok == {"decision": "allow"}, f"{lvl} swarm {action}: {ok}"

        for lvl in ("L2", "level-2", "level_2", "level2"):
            blocked = fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": lvl,
                "toolCall": {"name": "swarm", "args": {"action": "add", "name": "worker-1"}},
            })
            assert blocked["decision"] == "deny", f"{lvl} swarm add: {blocked}"

        for lvl in ("worker", "swarm", "swarm_worker"):
            ok = fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": lvl,
                "toolCall": {"name": "swarm", "args": {"action": "add", "name": "worker-1"}},
            })
            assert ok == {"decision": "allow"}, f"{lvl} swarm add: {ok}"

        for action in ("status", "kill", "model", "title", "models"):
            ok_l2 = fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": "L2",
                "toolCall": {"name": "swarm", "args": {"action": action}},
            })
            assert ok_l2 == {"decision": "allow"}, f"L2 swarm {action}: {ok_l2}"

    def test_swarm_add_hard_blocked_even_on_fanout_law_override(self, tmp_path: Path) -> None:
        repo = tmp_path / "hardblock_repo"
        ops = repo / ".ops"
        ops.mkdir(parents=True)
        cwd = str(repo)
        (ops / "fractalpus.json").write_text(
            json.dumps({"topology": {"fanout_law": {"L0": "swarm:worker", "L1": "swarm:worker"}}}),
            encoding="utf-8",
        )
        l0_roles = "<chief_of_staff|researcher|architect|builder|coordinator|verifier|integrator|skeptic>"
        l1_roles = "<chief_of_staff|researcher|architect|builder|verifier|integrator|skeptic>"
        for lvl, target, roles in (("L0", "L1", l0_roles), ("L1", "L2", l1_roles)):
            deny = fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": lvl,
                "toolCall": {"name": "swarm", "args": {"action": "add", "name": "bypass"}},
            })
            assert deny["decision"] == "deny", f"{lvl} unexpectedly allowed: {deny}"
            assert f"fractalpus bus launch-one --level {target} --role {roles} --auto-role-layer" in deny["reason"]

        # enforce_topology_hook: false kill-switch remains respected
        (ops / "fractalpus.json").write_text(
            json.dumps({"topology": {"enforce_topology_hook": False}}),
            encoding="utf-8",
        )
        ok = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L0",
            "toolCall": {"name": "swarm", "args": {"action": "add", "name": "killswitch"}},
        })
        assert ok == {"decision": "allow"}

    def test_fail_closed_level_resolution_and_normalization(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        repo = tmp_path / "failclosed_repo"
        repo.mkdir()
        cwd = str(repo)

        # level-0 / level-1 / level_0 / level_1 / garbage strings fail closed to L0 or L1 -> deny
        for raw_lvl, expected_target in (
            ("level-0", "L1"),
            ("level_0", "L1"),
            ("level0", "L1"),
            ("level-1", "L2"),
            ("level_1", "L2"),
            ("level1", "L2"),
            ("unknown-tier", "L1"),
            ("garbage!!!", "L1"),
        ):
            deny = fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": raw_lvl,
                "toolCall": {"name": "swarm", "args": {"action": "add", "name": "w1"}},
            })
            assert deny["decision"] == "deny", f"{raw_lvl!r} not denied: {deny}"
            assert f"fractalpus bus launch-one --level {expected_target}" in deny["reason"]

        # Missing/unregistered conversationId resolves to L0 -> denied
        unreg = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "conversationId": "cid-does-not-exist",
            "toolCall": {"name": "swarm", "args": {"action": "add", "name": "w1"}},
        })
        assert unreg["decision"] == "deny", unreg
        assert "fractalpus bus launch-one --level L1" in unreg["reason"]

        missing_cid = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "toolCall": {"name": "swarm", "args": {"action": "add", "name": "w1"}},
        })
        assert missing_cid["decision"] == "deny", missing_cid
        assert "fractalpus bus launch-one --level L1" in missing_cid["reason"]

        # Exception in resolve_shift_card fails closed to L0 -> denied
        def _boom(**_kwargs: Any) -> Any:
            raise RuntimeError("shift card lookup failed")

        monkeypatch.setattr(pcp_engine, "resolve_shift_card", _boom)
        exc_deny = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "conversationId": "cid-boom",
            "toolCall": {"name": "swarm", "args": {"action": "add", "name": "w1"}},
        })
        assert exc_deny["decision"] == "deny", exc_deny
        assert "fractalpus bus launch-one --level L1" in exc_deny["reason"]

    def test_codex_and_antigravity_payload_formats(self, tmp_path: Path) -> None:
        repo = tmp_path / "fmt_repo"
        repo.mkdir()
        cwd = str(repo)

        # Antigravity deny & allow
        ag_deny = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L1",
            "toolCall": {"name": "write_file", "args": {"Path": str(repo / "app" / "main.py")}},
        })
        assert ag_deny["decision"] == "deny"
        assert "[FRACTAL-TOPOLOGY GUARD]" in ag_deny["reason"]

        ag_allow = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L1",
            "toolCall": {"name": "write_file", "args": {"Path": str(repo / ".ops" / "CURRENT.md")}},
        })
        assert ag_allow == {"decision": "allow"}

        # Codex tool_name/tool_input deny & allow
        cx_deny = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L0",
            "tool_name": "Edit",
            "tool_input": {"file_path": str(repo / "lib" / "core.py")},
        })
        assert cx_deny["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
        assert cx_deny["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "fractalpus bus launch-one --level L1" in cx_deny["hookSpecificOutput"]["permissionDecisionReason"]

        cx_allow = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L0",
            "tool_name": "Edit",
            "tool_input": {"file_path": str(repo / ".ops" / "plan.md")},
        })
        assert cx_allow == {}

        # Generic tool/input format deny & allow
        gen_deny = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L1",
            "tool": "swarm",
            "input": {"action": "add", "name": "flat"},
        })
        assert gen_deny["hookSpecificOutput"]["permissionDecision"] == "deny"

        gen_allow = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L1",
            "tool": "swarm",
            "input": {"action": "status"},
        })
        assert gen_allow == {}

    def test_custom_forbid_direct_code_edits_at_override(self, tmp_path: Path) -> None:
        repo = tmp_path / "override_repo"
        ops = repo / ".ops"
        ops.mkdir(parents=True)
        cwd = str(repo)

        # Case 1: Only L0 forbidden -> L1 may edit code, L0 cannot
        (ops / "fractalpus.json").write_text(
            json.dumps({"topology": {"forbid_direct_code_edits_at": ["L0"]}}),
            encoding="utf-8",
        )
        assert fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L0",
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "a.py")}},
        })["decision"] == "deny"
        assert fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L1",
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "a.py")}},
        })["decision"] == "allow"
        # L1 swarm add still governed by fanout_law (org_bus:L2)
        assert fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L1",
            "toolCall": {"name": "swarm", "args": {"action": "add", "name": "w1"}},
        })["decision"] == "deny"

        # Case 2: L0, L1, L2 forbidden -> L2 code edits are ALSO denied (regression test for short-circuit bug!)
        (ops / "fractalpus.json").write_text(
            json.dumps({"topology": {"forbid_direct_code_edits_at": ["L0", "L1", "L2"]}}),
            encoding="utf-8",
        )
        l2_deny = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "a.py")}},
        })
        assert l2_deny["decision"] == "deny", l2_deny
        assert "[FRACTAL-TOPOLOGY GUARD]" in l2_deny["reason"]
        # L2 metadata edit remains allowed; strict L2 default denies native swarm add
        assert fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "toolCall": {"name": "write_file", "args": {"Path": str(repo / "work" / "deliverable.md")}},
        })["decision"] == "allow"
        assert fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "toolCall": {"name": "swarm", "args": {"action": "add", "name": "w1"}},
        })["decision"] == "deny"

        # Case 3: enforce_topology_hook=false disables guard completely
        (ops / "fractalpus.json").write_text(
            json.dumps({"topology": {"enforce_topology_hook": False}}),
            encoding="utf-8",
        )
        assert fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L0",
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "a.py")}},
        }) == {"decision": "allow"}
        assert fractal_topology_guard.handle_payload({"cwd": cwd, "level": "L0", "invocationNum": 0}) == {}

    def test_shift_card_resolution_index_and_artifact(self, tmp_path: Path) -> None:
        repo = tmp_path / "card_repo"
        repo.mkdir()
        cwd = str(repo)

        # Repo shifts index resolution
        pcp_engine.mint_shift_card(
            conversation_id="cid-idx-l0",
            level="L0",
            role="coordinator",
            slot="l0_exec",
            workspace_root=repo,
            strict_index=True,
        )
        pcp_engine.mint_shift_card(
            conversation_id="cid-idx-l2",
            level="L2",
            role="builder",
            slot="l2_build",
            workspace_root=repo,
            strict_index=True,
        )
        r_l0 = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "conversationId": "cid-idx-l0",
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "x.py")}},
        })
        assert r_l0["decision"] == "deny" and "launch-one --level L1" in r_l0["reason"]

        r_l2 = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "conversationId": "cid-idx-l2",
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "x.py")}},
        })
        assert r_l2["decision"] == "deny" and "launch-one --level L3" in r_l2["reason"]

        # Artifact directory pcp_card.json resolution
        art = tmp_path / "art_l1"
        pcp_engine.mint_shift_card(
            conversation_id="cid-art-l1",
            level="L1",
            role="coordinator",
            slot="l1_domain",
            workspace_root=repo,
            artifact_dir=art,
            strict_index=True,
        )
        r_l1 = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "conversationId": "cid-art-l1",
            "artifactDirectoryPath": str(art),
            "toolCall": {"name": "write_file", "args": {"Path": str(repo / "src" / "y.py")}},
        })
        assert r_l1["decision"] == "deny" and "launch-one --level L2" in r_l1["reason"]

    def test_pre_invocation_reminders(self, tmp_path: Path) -> None:
        repo = tmp_path / "rem_repo"
        repo.mkdir()
        cwd = str(repo)

        for lvl in ("L0", "L1"):
            rem = fractal_topology_guard.handle_payload({"cwd": cwd, "level": lvl, "invocationNum": 0})
            msg = rem["injectSteps"][0]["systemMessage"]["systemMessage"]
            if lvl == "L0":
                assert msg.startswith("[FRACTAL-TOPOLOGY GUARD] L0 | GREEN | delegate via fractalpus bus launch-one --level ")
            else:
                assert msg == (
                    "[FRACTAL-TOPOLOGY GUARD] L1 | GREEN | >=11 files: launch-one --level L2 | 1-10 files: launch-sniper --sniper-file <f>"
                )
            assert "\n" not in msg
            assert rem["terminationBehavior"] == ""
            pc = fractal_topology_guard.handle_payload(
                {"cwd": cwd, "level": lvl, "invocationNum": 1, "postCompaction": True}
            )
            pc_msg = pc["injectSteps"][0]["systemMessage"]["systemMessage"]
            assert "[FRACTAL-TOPOLOGY GUARD]" in pc_msg
            assert f"Active caller level is {lvl}" in pc_msg
            assert "fractalpus board" in pc_msg
            assert "\n" in pc_msg
            assert fractal_topology_guard.handle_payload({"cwd": cwd, "level": lvl, "invocationNum": 1}) == {}

        l2_art = tmp_path / "l2_rem_art"
        l2_rem = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(l2_art),
            "invocationNum": 0,
        })
        l2_pulse = l2_rem["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert l2_pulse == (
            "[FRACTAL-TOPOLOGY GUARD] L2 | GREEN | >=11 files: launch-one --level L3 | 1-10 files: launch-sniper --sniper-file <f>"
        )
        assert "\n" not in l2_pulse
        l2_pc = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(l2_art),
            "invocationNum": 1,
            "postCompaction": True,
        })
        l2_msg = l2_pc["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "[FRACTAL-TOPOLOGY GUARD]" in l2_msg
        assert "Active caller level is L2 (`org_bus:L3`)" in l2_msg
        assert "fractalpus bus launch-one --level L3" in l2_msg
        assert "verifier" in l2_msg.lower()
        assert l2_rem["terminationBehavior"] == ""
        assert fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(l2_art),
            "invocationNum": 1,
        }) == {}

        for lvl in ("L3", "worker"):
            assert fractal_topology_guard.handle_payload({"cwd": cwd, "level": lvl, "invocationNum": 0}) == {}

    def test_subprocess_cli_and_self_test(self, tmp_path: Path) -> None:
        repo = tmp_path / "cli_topo_repo"
        repo.mkdir()
        _, deny = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": str(repo),
                "level": "L0",
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "main.py")}},
            },
            cwd=repo,
            raw_bytes_prefix=b"\xef\xbb\xbf",
        )
        assert deny["decision"] == "deny"

        _, l1_swarm_deny = _run_hook_cli(
            "fractal_topology_guard.py",
            {
                "cwd": str(repo),
                "level": "L1",
                "toolCall": {"name": "swarm", "args": {"action": "add", "name": "flat-worker"}},
            },
            cwd=repo,
            raw_bytes_prefix=b"\xef\xbb\xbf",
        )
        assert l1_swarm_deny["decision"] == "deny"
        assert "fractalpus bus launch-one --level L2 --role " in l1_swarm_deny["reason"]
        assert "--auto-role-layer" in l1_swarm_deny["reason"]

        _, empty_out = _run_hook_cli("fractal_topology_guard.py", "", cwd=repo)
        assert empty_out == {}
        _, bad_out = _run_hook_cli("fractal_topology_guard.py", "{not-json", cwd=repo)
        assert bad_out["decision"] == "deny"
        assert bad_out["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "FAIL-CLOSED" in bad_out["hookSpecificOutput"]["permissionDecisionReason"]

        self_test = subprocess.run(
            [sys.executable, "-B", str(HOOKS_DIR / "fractal_topology_guard.py"), "--self-test"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert self_test.returncode == 0 and "PASS:" in self_test.stdout

    def test_runtime_ops_and_shifts_dirs_allow_and_spoof_deny(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        repo = tmp_path / "runtime_repo"
        ops = repo / ".ops"
        ops.mkdir(parents=True)
        cwd = str(repo)
        ext_ops = tmp_path / "ext_ops"
        ext_shifts = tmp_path / "ext_shifts"
        evil_ops = tmp_path / "ext_ops_evil"

        # Configure via .ops/fractalpus.json
        (ops / "fractalpus.json").write_text(
            json.dumps({
                "paths": {
                    "ops_runtime_dir": str(ext_ops),
                    "shifts_dir": str(ext_shifts),
                },
            }),
            encoding="utf-8",
        )
        for lvl in ("L0", "L1"):
            ok_ops = fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": lvl,
                "toolCall": {"name": "write_file", "args": {"Path": str(ext_ops / "wave4" / "plan.md")}},
            })
            assert ok_ops == {"decision": "allow"}, f"{lvl} ext_ops denied: {ok_ops}"

            ok_shifts = fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": lvl,
                "toolCall": {"name": "edit_file", "args": {"Path": str(ext_shifts / "index.json")}},
            })
            assert ok_shifts == {"decision": "allow"}, f"{lvl} ext_shifts denied: {ok_shifts}"

            # Sibling-prefix spoof must be DENIED
            deny_spoof = fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": lvl,
                "toolCall": {"name": "write_file", "args": {"Path": str(evil_ops / "src" / "app.py")}},
            })
            assert deny_spoof["decision"] == "deny", f"{lvl} spoof allowed: {deny_spoof}"
            assert "fractalpus bus launch-one --level" in deny_spoof["reason"]

            # Traversal escaping ext_ops into ext_ops_evil must be DENIED
            deny_esc = fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": lvl,
                "toolCall": {"name": "edit_file", "args": {"Path": str(ext_ops / ".." / "ext_ops_evil" / "src" / "app.py")}},
            })
            assert deny_esc["decision"] == "deny", f"{lvl} traversal allowed: {deny_esc}"

            # Repo product source remains DENIED
            deny_repo = fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": lvl,
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py")}},
            })
            assert deny_repo["decision"] == "deny", f"{lvl} repo src allowed: {deny_repo}"

        # Also verify env-var override FRACTALPUS_OPS_RUNTIME_DIR / FRACTALPUS_SHIFTS_DIR
        (ops / "fractalpus.json").unlink()
        env_ops = tmp_path / "env_ops"
        env_shifts = tmp_path / "env_shifts"
        monkeypatch.setenv("FRACTALPUS_OPS_RUNTIME_DIR", str(env_ops))
        monkeypatch.setenv("FRACTALPUS_SHIFTS_DIR", str(env_shifts))
        for lvl in ("L0", "L1"):
            assert fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": lvl,
                "toolCall": {"name": "write_file", "args": {"Path": str(env_ops / "manifest.json")}},
            }) == {"decision": "allow"}
            assert fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": lvl,
                "toolCall": {"name": "write_file", "args": {"Path": str(env_shifts / "card.json")}},
            }) == {"decision": "allow"}
            assert fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": lvl,
                "toolCall": {"name": "write_file", "args": {"Path": str(tmp_path / "env_ops_evil" / "a.py")}},
            })["decision"] == "deny"

        # Misconfigured ops_runtime_dir equal to ws_root or parent must NOT unlock repo source edits
        monkeypatch.setenv("FRACTALPUS_OPS_RUNTIME_DIR", str(repo))
        assert fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L0",
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py")}},
        })["decision"] == "deny"

        monkeypatch.setenv("FRACTALPUS_OPS_RUNTIME_DIR", str(tmp_path))
        assert fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L1",
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py")}},
        })["decision"] == "deny"

    def test_traversal_and_backslash_product_paths_denied(self, tmp_path: Path) -> None:
        repo = tmp_path / "trav_repo"
        repo.mkdir()
        cwd = str(repo)
        bad_paths = [
            ".ops/../src/app.py",
            ".ops\\..\\src\\app.py",
            "src\\app.py",
            "hooks\\session_start.py",
            "scripts\\org_bus.py",
            str(repo / ".ops" / ".." / "src" / "app.py"),
        ]
        for lvl, expected_next in (("L0", "L1"), ("L1", "L2")):
            for bad in bad_paths:
                res = fractal_topology_guard.handle_payload({
                    "cwd": cwd,
                    "level": lvl,
                    "toolCall": {"name": "edit_file", "args": {"Path": bad}},
                })
                assert res["decision"] == "deny", f"{lvl} unexpectedly allowed {bad!r}: {res}"
                assert f"fractalpus bus launch-one --level {expected_next}" in res["reason"]

    def test_missing_target_path_fail_closed_for_direct_edit_tools(self, tmp_path: Path) -> None:
        repo = tmp_path / "missing_target_repo"
        repo.mkdir()
        cwd = str(repo)
        non_patch_tools = (
            "write_file",
            "edit_file",
            "replace_file_content",
            "multi_replace_file_content",
            "write_to_file",
            "Edit",
            "Write",
            "MultiEdit",
            "NotebookEdit",
        )
        for tool_name in non_patch_tools:
            for bad_args in ({}, {"Path": ""}, {"Path": "   "}, {"Path": None}):
                for lvl, expected_next in (("L0", "L1"), ("L1", "L2")):
                    res = fractal_topology_guard.handle_payload({
                        "cwd": cwd,
                        "level": lvl,
                        "toolCall": {"name": tool_name, "args": bad_args},
                    })
                    assert res["decision"] == "deny", f"{lvl} {tool_name} {bad_args}: {res}"
                    assert f"fractalpus bus launch-one --level {expected_next}" in res["reason"]
                    assert "--auto-role-layer" in res["reason"]

                ok_l2 = fractal_topology_guard.handle_payload({
                    "cwd": cwd,
                    "level": "L2",
                    "toolCall": {"name": tool_name, "args": bad_args},
                })
                assert ok_l2 == {"decision": "allow"}, f"L2 {tool_name} {bad_args}: {ok_l2}"

    def test_artifact_directory_allow_and_ws_root_guard(self, tmp_path: Path) -> None:
        repo = tmp_path / "art_guard_repo"
        repo.mkdir()
        cwd = str(repo)
        art = tmp_path / "conv_artifact"
        art_evil = tmp_path / "conv_artifact_evil"

        for lvl in ("L0", "L1"):
            ok_art = fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": lvl,
                "artifactDirectoryPath": str(art),
                "toolCall": {"name": "write_file", "args": {"Path": str(art / "scratch" / "plan.md")}},
            })
            assert ok_art == {"decision": "allow"}, f"{lvl} artifact child denied: {ok_art}"

            # Sibling-prefix spoof of artifactDirectoryPath must be DENIED
            deny_art_spoof = fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": lvl,
                "artifactDirectoryPath": str(art),
                "toolCall": {"name": "write_file", "args": {"Path": str(art_evil / "src" / "app.py")}},
            })
            assert deny_art_spoof["decision"] == "deny"

            # artifactDirectoryPath == ws_root must NOT allow writing src/app.py
            deny_eq = fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": lvl,
                "artifactDirectoryPath": cwd,
                "toolCall": {"name": "write_file", "args": {"Path": str(repo / "src" / "app.py")}},
            })
            assert deny_eq["decision"] == "deny", f"{lvl} artifact==ws_root allowed src/app.py: {deny_eq}"
            assert "fractalpus bus launch-one --level" in deny_eq["reason"]

            # artifactDirectoryPath == parent(ws_root) must NOT allow writing src/app.py
            deny_parent = fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": lvl,
                "artifactDirectoryPath": str(tmp_path),
                "toolCall": {"name": "write_file", "args": {"Path": str(repo / "src" / "app.py")}},
            })
            assert deny_parent["decision"] == "deny", f"{lvl} artifact==parent allowed src/app.py: {deny_parent}"

    def test_l3_normalization_and_fanout_law_compat(self, tmp_path: Path) -> None:
        repo = tmp_path / "l3_repo"
        ops = repo / ".ops"
        ops.mkdir(parents=True)
        cwd = str(repo)

        for raw_lvl in ("L3", "l3", "level-3", "level_3", "level3", "level 3", "3"):
            assert fractal_topology_guard._normalize_level(raw_lvl) == "L3"
            assert fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": raw_lvl,
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "impl.py")}},
            }) == {"decision": "allow"}
            assert fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": raw_lvl,
                "toolCall": {"name": "swarm", "args": {"action": "add", "name": "sub-1"}},
            }) == {"decision": "allow"}
            assert fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": raw_lvl,
                "toolCall": {"name": "invoke_subagent", "args": {"Role": "Verifier"}},
            }) == {"decision": "allow"}

        # L2 dual-mode law "org_bus:L3|swarm:worker" in nudge mode must NOT block swarm add or trigger L0/L1 reminder
        (ops / "fractalpus.json").write_text(
            json.dumps({
                "topology": {
                    "l2_enforce_mode": "nudge",
                    "fanout_law": {"L2": "org_bus:L3|swarm:worker", "L3": "swarm:subagent"},
                }
            }),
            encoding="utf-8",
        )
        l2_art = tmp_path / "l2_dual_art"
        assert fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(l2_art),
            "toolCall": {"name": "swarm", "args": {"action": "add", "name": "worker-1"}},
        }) == {"decision": "allow"}
        rem = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(l2_art),
            "invocationNum": 0,
        })
        rem_msg = rem["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert rem_msg.startswith("[FRACTAL-TOPOLOGY GUARD] L2 | GREEN |")
        assert "\n" not in rem_msg
        rem_pc = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(l2_art),
            "invocationNum": 1,
            "postCompaction": True,
        })
        assert "L2->L3 Decomposition Contract" in rem_pc["injectSteps"][0]["systemMessage"]["systemMessage"]

        # Strict L2 law without |swarm: still blocks swarm add
        (ops / "fractalpus.json").write_text(
            json.dumps({"topology": {"fanout_law": {"L2": "org_bus:L3"}}}),
            encoding="utf-8",
        )
        strict_swarm = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(l2_art),
            "toolCall": {"name": "swarm", "args": {"action": "add", "name": "worker-2"}},
        })
        assert strict_swarm["decision"] == "deny"
        assert "launch-one --level L3" in strict_swarm["reason"]

    def test_l2_sidecar_nudge_strict_sniper_and_delegation(self, tmp_path: Path) -> None:
        repo = tmp_path / "l2_sidecar_repo"
        ops = repo / ".ops"
        ops.mkdir(parents=True)
        cwd = str(repo)

        # Concern bucket classifier checks
        assert fractal_topology_guard._classify_concern_bucket("scripts/org_bus.py") == "code"
        assert fractal_topology_guard._classify_concern_bucket("crates/core/lib.rs") == "code"
        assert fractal_topology_guard._classify_concern_bucket("app/index.ts") == "code"
        assert fractal_topology_guard._classify_concern_bucket("tests/test_hooks_e2e.py") == "tests"
        assert fractal_topology_guard._classify_concern_bucket("pkg/foo_test.py") == "tests"
        assert fractal_topology_guard._classify_concern_bucket("docs/guide.md") == "docs"
        assert fractal_topology_guard._classify_concern_bucket("pcp/levels/l3.md") == "docs"
        assert fractal_topology_guard._classify_concern_bucket("README.md") == "docs"
        assert fractal_topology_guard._classify_concern_bucket("fractalpus.config.json") == "config"
        assert fractal_topology_guard._classify_concern_bucket("pyproject.toml") == "config"

        # Explicit nudge mode: 1 file + metadata edits stay silent; 2nd concern via apply_patch queues nudge
        (ops / "fractalpus.json").write_text(
            json.dumps({"topology": {"l2_enforce_mode": "nudge", "l2_direct_edit_soft_limit": 2}}),
            encoding="utf-8",
        )
        art = tmp_path / "nudge_art"
        assert fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(art),
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / ".ops" / "plan.md")}},
        }) == {"decision": "allow"}
        assert fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(art),
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "scripts" / "a.py")}},
        }) == {"decision": "allow"}
        assert fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(art),
            "invocationNum": 1,
        }) == {}

        # Crossing edit with impulse pattern still emits Impulse-Gate AND queues pending_nudge
        cross_res = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(art),
            "toolCall": {
                "name": "edit_file",
                "args": {"Path": str(repo / "tests" / "test_a.py"), "Replacement": "time.sleep(0.1)"},
            },
        })
        assert "[IMPULSE-GATE — CURE THE SOURCE]" in cross_res["injectSteps"][0]["systemMessage"]["systemMessage"]
        state_file = art / "scratch" / ".topology_l2_state.json"
        assert state_file.is_file()
        state = json.loads(state_file.read_text(encoding="utf-8"))
        assert state["pending_nudge"] is True
        assert sorted(state["concern_buckets"]) == ["code", "tests"]

        nudge = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(art),
            "invocationNum": 2,
        })
        nudge_msg = nudge["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "[FRACTAL-TOPOLOGY L2->L3 NUDGE]" in nudge_msg
        assert "fractalpus bus launch-one --level L3" in nudge_msg
        assert "invoke_subagent" in nudge_msg
        assert "verifier" in nudge_msg.lower()
        assert json.loads(state_file.read_text(encoding="utf-8"))["pending_nudge"] is False

        # Concern-only threshold crossing when soft_limit is raised to 5 (in nudge mode)
        (ops / "fractalpus.json").write_text(
            json.dumps({"topology": {"l2_enforce_mode": "nudge", "l2_direct_edit_soft_limit": 5}}),
            encoding="utf-8",
        )
        art_c = tmp_path / "concern_art"
        patch = "\n".join([
            "*** Begin Patch",
            "*** Update File: scripts/m.py",
            "*** Update File: docs/m.md",
            "*** End Patch",
        ])
        assert fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(art_c),
            "toolCall": {"name": "apply_patch", "args": {"patch": patch}},
        }) == {"decision": "allow"}
        assert json.loads((art_c / "scratch" / ".topology_l2_state.json").read_text(encoding="utf-8"))["pending_nudge"] is True

        # Nudge mode retains legacy invoke_subagent delegation & verifier_spawned tracking
        art_nd = tmp_path / "nudge_del_art"
        fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(art_nd),
            "toolCall": {"name": "invoke_subagent", "args": {"Role": "Implementer", "brief": "verify locally"}},
        })
        nd_state = json.loads((art_nd / "scratch" / ".topology_l2_state.json").read_text(encoding="utf-8"))
        assert nd_state["l3_delegations"] == 1 and nd_state["verifier_spawned"] is False
        fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(art_nd),
            "toolCall": {"name": "invoke_subagent", "args": {"Role": "Skeptic Reviewer"}},
        })
        nd_state2 = json.loads((art_nd / "scratch" / ".topology_l2_state.json").read_text(encoding="utf-8"))
        assert nd_state2["l3_delegations"] == 2 and nd_state2["verifier_spawned"] is True

        # Strict mode blocks crossing edit until org_bus --level L3 launch (invoke_subagent/swarm:add do NOT unlock)
        (ops / "fractalpus.json").write_text(
            json.dumps({"topology": {"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 2}}),
            encoding="utf-8",
        )
        art_s = tmp_path / "strict_art"
        assert fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(art_s),
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "scripts" / "s1.py")}},
        }) == {"decision": "allow"}
        blocked = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(art_s),
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "scripts" / "s2.py"), "Replacement": "time.sleep(1)"}},
        })
        assert blocked["decision"] == "deny"
        assert "[FRACTAL-TOPOLOGY GUARD] STRICT L2->L3 BLOCK" in blocked["reason"]
        # Strict mode: L2 native `swarm add` is unconditionally denied (no delegation counted)
        swarm_denied = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(art_s),
            "toolCall": {"name": "swarm", "args": {"action": "add", "name": "l3-impl", "brief": "verify locally"}},
        })
        assert swarm_denied["decision"] == "deny"
        assert "fractalpus bus launch-one --level L3" in swarm_denied["reason"]
        s_state0 = json.loads((art_s / "scratch" / ".topology_l2_state.json").read_text(encoding="utf-8"))
        assert s_state0["l3_delegations"] == 0
        # Strict mode: invoke_subagent must NOT increment l3_delegations, set verifier_spawned, or unlock direct edits
        fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(art_s),
            "toolCall": {"name": "invoke_subagent", "args": {"Role": "Implementer", "brief": "verify locally"}},
        })
        s_state_sub = json.loads((art_s / "scratch" / ".topology_l2_state.json").read_text(encoding="utf-8"))
        assert s_state_sub["l3_delegations"] == 0 and s_state_sub["verifier_spawned"] is False
        still_blocked = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(art_s),
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "scripts" / "s2.py")}},
        })
        assert still_blocked["decision"] == "deny"
        assert "[FRACTAL-TOPOLOGY GUARD] STRICT L2->L3 BLOCK" in still_blocked["reason"]
        # Strict mode: ONLY org_bus / fractalpus bus --level L3 launch unlocks direct edits
        fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(art_s),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "fractalpus bus launch-one --level L3 --role builder"}},
        })
        s_state = json.loads((art_s / "scratch" / ".topology_l2_state.json").read_text(encoding="utf-8"))
        assert s_state["l3_delegations"] == 1 and s_state["verifier_spawned"] is False
        # Unlocked after org_bus L3 delegation
        assert fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(art_s),
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "scripts" / "s2.py")}},
        }) == {"decision": "allow"}
        # Strict mode: org_bus L3 launch with verifier role sets verifier_spawned
        fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(art_s),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "fractalpus bus launch-one --level L3 --role verifier"}},
        })
        s_state2 = json.loads((art_s / "scratch" / ".topology_l2_state.json").read_text(encoding="utf-8"))
        assert s_state2["l3_delegations"] == 2 and s_state2["verifier_spawned"] is True

        # Shift card sniper:true allows <=3 files even in strict mode, blocks on 4th
        art_sn = tmp_path / "sniper_art"
        card_dir = art_sn / "scratch"
        card_dir.mkdir(parents=True)
        (card_dir / "pcp_card.json").write_text(
            json.dumps({
                "conversation_id": "cid-sniper-test",
                "level": "L2",
                "role": "builder",
                "sniper": True,
            }),
            encoding="utf-8",
        )
        for rel in ("scripts/sn1.py", "scripts/sn2.py", "scripts/sn3.py"):
            assert fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "conversationId": "cid-sniper-test",
                "artifactDirectoryPath": str(art_sn),
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / rel)}},
            }) == {"decision": "allow"}
        assert fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "conversationId": "cid-sniper-test",
            "artifactDirectoryPath": str(art_sn),
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "scripts" / "sn4.py")}},
        })["decision"] == "deny"

        # Off mode disables L2 PreInvocation reminder and sidecar enforcement (when dual-mode fanout_law is set)
        (ops / "fractalpus.json").write_text(
            json.dumps({
                "topology": {
                    "l2_enforce_mode": "off",
                    "fanout_law": {"L2": "org_bus:L3|swarm:worker", "L3": "swarm:subagent"},
                }
            }),
            encoding="utf-8",
        )
        art_off = tmp_path / "off_art"
        assert fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(art_off),
            "invocationNum": 0,
        }) == {}
        for rel in ("scripts/o1.py", "scripts/o2.py", "docs/o.md"):
            assert fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": "L2",
                "artifactDirectoryPath": str(art_off),
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / rel)}},
            }) == {"decision": "allow"}
        assert not (art_off / "scratch" / ".topology_l2_state.json").exists()

        # Unwritable artifactDirectoryPath falls back to tempdir cleanly
        (ops / "fractalpus.json").write_text(
            json.dumps({"topology": {"l2_enforce_mode": "nudge"}}),
            encoding="utf-8",
        )
        bad_art = tmp_path / "not_a_dir"
        bad_art.write_text("file", encoding="utf-8")
        fb_cid = f"cid-fb-{os.getpid()}"
        fb_path = fractal_topology_guard._l2_temp_state_path({"conversationId": fb_cid})
        try:
            for rel in ("scripts/f1.py", "tests/test_f1.py"):
                assert fractal_topology_guard.handle_payload({
                    "cwd": cwd,
                    "level": "L2",
                    "conversationId": fb_cid,
                    "artifactDirectoryPath": str(bad_art),
                    "toolCall": {"name": "edit_file", "args": {"Path": str(repo / rel)}},
                }) == {"decision": "allow"}
            assert fb_path.is_file()
            fb_nudge = fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": "L2",
                "conversationId": fb_cid,
                "artifactDirectoryPath": str(bad_art),
                "invocationNum": 1,
            })
            assert "[FRACTAL-TOPOLOGY L2->L3 NUDGE]" in fb_nudge["injectSteps"][0]["systemMessage"]["systemMessage"]
        finally:
            fb_path.unlink(missing_ok=True)

    def test_l4_launch_hard_blocked_at_all_levels(self, tmp_path: Path) -> None:
        repo = tmp_path / "l4_repo"
        repo.mkdir()
        cwd = str(repo)

        bad_cmds = (
            "python -B scripts/org_bus.py launch-one --level L4 --role builder",
            "python -B scripts/org_bus.py launch-one --level=L5 --role builder",
            "fractalpus bus launch --level level-4",
            'fractalpus bus launch-one --level "level_4" --role builder',
            "python scripts/org_bus.py launch-one --level level4",
            "python scripts/org_bus.py launch-batch --level 4 --manifest m.json",
            "gh pr create --title x; python scripts/org_bus.py launch-one --level L4",
        )
        for lvl in ("L0", "L1", "L2", "L3", "worker"):
            for cmd in bad_cmds:
                res = fractal_topology_guard.handle_payload({
                    "cwd": cwd,
                    "level": lvl,
                    "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                })
                assert res["decision"] == "deny", (lvl, cmd, res)
                assert "[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: Depth > L3 (L4+) is forbidden" in res["reason"]

        for tool_name in ("bash", "shell", "exec_command", "terminal", "powershell", "cmd"):
            res = fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": "L3",
                "tool_name": tool_name,
                "tool_input": {"command": "python scripts/org_bus.py launch-one --level L4"},
            })
            assert res["hookSpecificOutput"]["permissionDecision"] == "deny", (tool_name, res)

        # W13-5 Req 1: L3 is hard-blocked from `launch-one` at ANY target level
        for l3_cmd in (
            "python -B scripts/org_bus.py launch-one --level L3 --role builder",
            "python -B scripts/org_bus.py launch-one --level L2 --role builder",
            "fractalpus bus launch-one --level L3 --role builder",
        ):
            l3_deny = fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": "L3",
                "toolCall": {"name": "run_command", "args": {"CommandLine": l3_cmd}},
            })
            assert l3_deny["decision"] == "deny", (l3_cmd, l3_deny)
            assert "[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: L3 must not call bus `launch-one`" in l3_deny["reason"]

        # Valid L2->L3 launch and harmless mentions at L3 are NOT blocked
        l2_ok = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(tmp_path / "l2_ok_art"),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "python -B scripts/org_bus.py launch-one --level L3 --role builder"}},
        })
        assert l2_ok == {"decision": "allow"}, l2_ok

        for ok_cmd in (
            'git commit -m "block org_bus.py launch-one --level L4"',
            'echo "org_bus.py launch-one --level L4"',
        ):
            ok_res = fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": "L3",
                "toolCall": {"name": "run_command", "args": {"CommandLine": ok_cmd}},
            })
            assert ok_res == {"decision": "allow"}, (ok_cmd, ok_res)

    def test_hook_templates_use_fractalpus_cli_and_no_legacy_prefix(self, tmp_path: Path) -> None:
        repo = tmp_path / "cli_tmpl_repo"
        repo.mkdir()
        cwd = str(repo)
        topo = fractal_topology_guard._load_topology(repo)

        # PreInvocation reminders for L0, L1, L2
        for lvl in ("L0", "L1"):
            rem = fractal_topology_guard.handle_payload({"cwd": cwd, "level": lvl, "invocationNum": 0})
            msg = rem["injectSteps"][0]["systemMessage"]["systemMessage"]
            assert "launch-one --level" in msg
            assert "\n" not in msg
            pc_msg = fractal_topology_guard.handle_payload(
                {"cwd": cwd, "level": lvl, "invocationNum": 1, "postCompaction": True}
            )["injectSteps"][0]["systemMessage"]["systemMessage"]
            assert "fractalpus board" in pc_msg
            assert "python -B scripts/org_bus.py" not in msg + pc_msg
            assert "gh_board.py" not in msg + pc_msg

        l2_art = tmp_path / "cli_tmpl_l2_art"
        l2_rem = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(l2_art),
            "invocationNum": 0,
        })
        l2_msg = l2_rem["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "launch-one --level L3" in l2_msg
        assert "python -B scripts/org_bus.py" not in l2_msg
        l2_pc = fractal_topology_guard.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(l2_art),
            "invocationNum": 1,
            "postCompaction": True,
        })
        l2_pc_msg = l2_pc["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "fractalpus bus launch-one --level L3" in l2_pc_msg
        assert "python -B scripts/org_bus.py" not in l2_pc_msg

        # build_guard_message variants
        for kind in ("reminder", "swarm_add", "direct_edit"):
            built = fractal_topology_guard.build_guard_message("L0", kind, "src/app.py", topo)
            assert "fractalpus bus launch-one --level L1" in built
            assert "fractalpus board" in built
            assert "python -B scripts/org_bus.py" not in built
            assert "gh_board.py" not in built

        # nudge & strict block messages
        sample_state = {"edited_files": ["src/a.py", "tests/test_a.py"], "concern_buckets": ["code", "tests"]}
        nudge_msg = fractal_topology_guard._build_l2_pending_nudge(sample_state, topo)
        strict_msg = fractal_topology_guard._build_l2_strict_block_message(sample_state, topo)
        for text in (nudge_msg, strict_msg):
            assert "fractalpus bus launch-one --level L3" in text
            assert "python -B scripts/org_bus.py" not in text

    def test_legacy_org_bus_and_fractalpus_bus_both_detected_for_l3_and_l4(self, tmp_path: Path) -> None:
        repo = tmp_path / "compat_det_repo"
        repo.mkdir()
        cwd = str(repo)

        for cmd in (
            "python -B scripts/org_bus.py launch-one --level L3 --role builder",
            "fractalpus bus launch-one --level L3 --role builder",
        ):
            is_del, is_verif = fractal_topology_guard._is_l3_delegation_call(
                "run_command", {"CommandLine": cmd}
            )
            assert is_del is True and is_verif is False, (cmd, is_del, is_verif)

        for cmd in (
            "python -B scripts/org_bus.py launch-one --level L3 --role verifier",
            "fractalpus bus launch-one --level L3 --role verifier",
        ):
            is_del, is_verif = fractal_topology_guard._is_l3_delegation_call(
                "run_command", {"CommandLine": cmd}
            )
            assert is_del is True and is_verif is True, (cmd, is_del, is_verif)

        for cmd in (
            "python -B scripts/org_bus.py launch-one --level L4 --role builder",
            "fractalpus bus launch-one --level L4 --role builder",
        ):
            res = fractal_topology_guard.handle_payload({
                "cwd": cwd,
                "level": "L3",
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
            })
            assert res["decision"] == "deny", (cmd, res)
            assert "HARD BLOCK: Depth > L3 (L4+) is forbidden" in res["reason"]

    def test_portfolio_pulse_excludes_retired_and_archived_shift_cards(self, tmp_path: Path) -> None:
        repo = tmp_path / "pulse_repo"
        repo.mkdir()
        shifts_dir = tmp_path / "shifts"
        shifts_dir.mkdir()
        ops_rt = tmp_path / "ops_rt"
        (ops_rt / "wave6").mkdir(parents=True)
        (ops_rt / "archive").mkdir(parents=True)

        # Only 1 truly active shift card
        (shifts_dir / "active_1.json").write_text(
            json.dumps({"conversation_id": "cid-active-1", "status": "active"}),
            encoding="utf-8",
        )
        # Excluded shift cards
        (shifts_dir / "retired_status.json").write_text(
            json.dumps({"conversation_id": "cid-ret-status", "status": "retired"}),
            encoding="utf-8",
        )
        (shifts_dir / "retired_utc.json").write_text(
            json.dumps({"conversation_id": "cid-ret-utc", "status": "active", "retired_utc": "2026-12-18T12:00:00Z"}),
            encoding="utf-8",
        )
        (shifts_dir / "archived_flag.json").write_text(
            json.dumps({"conversation_id": "cid-archived", "status": "active", "archived": True}),
            encoding="utf-8",
        )
        (shifts_dir / "archive").mkdir()
        (shifts_dir / "archive" / "old_active.json").write_text(
            json.dumps({"conversation_id": "cid-old-active", "status": "active"}),
            encoding="utf-8",
        )
        # Excluded manifests (archived flag & archive dir)
        (ops_rt / "wave6" / "manifest_archived.json").write_text(
            json.dumps({"status": "active", "archived": True, "conversations": [{"conversation_id": "cid-m-arch", "slot": "a"}]}),
            encoding="utf-8",
        )
        (ops_rt / "archive" / "manifest_old.json").write_text(
            json.dumps({"status": "active", "conversations": [{"conversation_id": "cid-m-old", "slot": "o"}]}),
            encoding="utf-8",
        )

        pulse = fractal_topology_guard.evaluate_portfolio_pulse(
            repo,
            cfg={"paths": {"shifts_dir": str(shifts_dir), "ops_runtime_dir": str(ops_rt)}},
            commits=["fix(a): one (#1)", "fix(b): two (#2)", "fix(c): three (#3)"],
        )
        assert pulse["active_shifts"] == 1, pulse
        assert pulse["state"] == "thrashing_warning", pulse
        assert "active_shifts=1<2" in pulse["reason"], pulse


# =============================================================================
# 2. hooks/guard_universal_safety.py
# =============================================================================


class TestGuardUniversalSafety:
    @pytest.mark.parametrize("cmd", [
        "git push --force origin feat/x",
        "git push -f origin feat/x",
        "git push --force-with-lease origin feat/x",
        "git -C some_repo push --force origin feat/x",
        "echo ready; git push --force origin feat/x",
        "git push --no-verify origin feat/x",
        "git commit --no-verify -m 'bypass'",
        "git commit -n -m 'skip'",
        "git -c core.hooksPath=/dev/null push origin feat/x",
        "git push origin main",
        "git push -u origin main",
        "git push origin master",
        "git push origin HEAD:main",
        "git push origin HEAD:master",
        "rm -rf /tmp/my_worktree",
        "rm -rf D:/repos/project-worktrees/feat-1",
        "Remove-Item -Recurse -Force C:/repos/project_wt",
        "taskkill /F /IM python.exe",
        "Stop-Process -Name python -Force",
        "pkill -9 uvicorn",
        "killall node",
    ])
    def test_dangerous_commands_denied(self, tmp_path: Path, cmd: str) -> None:
        res = guard_universal_safety.evaluate_command(cmd, cwd=str(tmp_path))
        assert res["decision"] == "deny", f"Expected deny for {cmd!r}, got {res}"
        assert res.get("reason"), f"Missing deny reason for {cmd!r}"

    @pytest.mark.parametrize("cmd", [
        "git status --short",
        "git push -n origin feat/dry-run",
        "git push origin main-docs",
        "git push origin feat/issue-11",
        "git worktree remove D:/repos/project-worktrees/feat-1",
        "Stop-Process -Id 12345 -Force",
        "taskkill /PID 12345 /F",
        "rm -rf /tmp/build_cache",
        "pytest tests -v",
    ])
    def test_safe_commands_allowed(self, tmp_path: Path, cmd: str) -> None:
        res = guard_universal_safety.evaluate_command(cmd, cwd=str(tmp_path))
        assert res == {"decision": "allow"}, f"False positive deny for {cmd!r}: {res}"

    @pytest.mark.parametrize("secret_kind", ["openai", "github", "google", "hf", "private_key"])
    def test_staged_secret_detection_blocks_commit(self, tmp_path: Path, secret_kind: str) -> None:
        repo = _init_git_repo(tmp_path / f"sec_{secret_kind}")
        (repo / "config.txt").write_text(f"token={_synthetic_secret(secret_kind)}\n", encoding="utf-8")
        _run_git(repo, "add", "config.txt")

        res = guard_universal_safety.evaluate_command(f'git -C "{repo}" commit -m "oops"', cwd=str(repo))
        assert res["decision"] == "deny", f"{secret_kind} not caught: {res}"
        assert "secret" in res["reason"].lower() or "private-key" in res["reason"].lower()

    def test_clean_staged_commit_allowed(self, tmp_path: Path) -> None:
        repo = _init_git_repo(tmp_path / "clean_repo")
        (repo / "notes.md").write_text("clean content with no credentials\n", encoding="utf-8")
        _run_git(repo, "add", "notes.md")

        res = guard_universal_safety.evaluate_command(f'git -C "{repo}" commit -m "docs: add notes"', cwd=str(repo))
        assert res == {"decision": "allow"}, res

    def test_oversized_staged_blob_blocked_using_index_size(self, tmp_path: Path) -> None:
        repo = _init_git_repo(tmp_path / "blob_repo")
        ops = repo / ".ops"
        ops.mkdir(parents=True)
        (ops / "fractalpus.json").write_text(
            json.dumps({"safety_rails": {"max_staged_blob_mb": 0.05}}),
            encoding="utf-8",
        )
        big = repo / "asset.bin"
        big.write_bytes(b"x" * (100 * 1024))  # ~0.10 MB > 0.05 MB configured limit
        _run_git(repo, "add", "asset.bin")

        res = guard_universal_safety.evaluate_command(f'git -C "{repo}" commit -m "add blob"', cwd=str(repo))
        assert res["decision"] == "deny", res
        assert "Staged Git blob" in res["reason"]

        # Unstage oversized file, stage small version, then bloat working tree only -> must ALLOW
        _run_git(repo, "rm", "--cached", "asset.bin")
        big.write_bytes(b"small")
        _run_git(repo, "add", "asset.bin")
        big.write_bytes(b"y" * (200 * 1024))  # unstaged working-tree growth only
        res_ok = guard_universal_safety.evaluate_command(f'git -C "{repo}" commit -m "small staged"', cwd=str(repo))
        assert res_ok == {"decision": "allow"}, res_ok

        # Direct check of default 50 MB threshold parameter via helper boundary
        assert guard_universal_safety._MAX_BLOB_BYTES == 50 * 1024 * 1024

    def test_project_forbidden_path_patterns_and_merged_branch_push(self, tmp_path: Path) -> None:
        repo = _init_git_repo(tmp_path / "pat_repo")
        ops = repo / ".ops"
        ops.mkdir(parents=True)
        (ops / "fractalpus.json").write_text(
            json.dumps({"safety_rails": {"forbidden_path_patterns": [r"private_vault/", r"\.prod\.env$"]}}),
            encoding="utf-8",
        )
        d1 = guard_universal_safety.evaluate_command("cat private_vault/keys.txt", cwd=str(repo))
        assert d1["decision"] == "deny" and "forbidden_path_pattern" in d1["reason"]

        d2 = guard_universal_safety.evaluate_command("Get-Content app.prod.env", cwd=str(repo))
        assert d2["decision"] == "deny" and "forbidden_path_pattern" in d2["reason"]

        ok = guard_universal_safety.evaluate_command("cat README.md", cwd=str(repo))
        assert ok == {"decision": "allow"}

        # Merged-branch push check against a real local bare origin remote
        bare = tmp_path / "origin.git"
        bare.mkdir()
        _run_git(bare, "init", "--bare", "-b", "main")
        _run_git(repo, "remote", "add", "origin", str(bare))
        (repo / "README.md").write_text("init\n", encoding="utf-8")
        _run_git(repo, "add", "README.md")
        _run_git(repo, "commit", "-m", "init")
        _run_git(repo, "push", "-u", "origin", "main")

        _run_git(repo, "checkout", "-b", "feat/old-merged")
        (repo / "feat.txt").write_text("done\n", encoding="utf-8")
        _run_git(repo, "add", "feat.txt")
        _run_git(repo, "commit", "-m", "feat")
        _run_git(repo, "push", "-u", "origin", "feat/old-merged")

        _run_git(repo, "checkout", "main")
        _run_git(repo, "merge", "--ff-only", "feat/old-merged")
        _run_git(repo, "push", "origin", "main")

        blocked = guard_universal_safety.evaluate_command(
            f'git -C "{repo}" push origin feat/old-merged',
            cwd=str(repo),
        )
        assert blocked["decision"] == "deny" and "already merged" in blocked["reason"]

    def test_safety_rail_override_and_subprocess_formats(self, tmp_path: Path) -> None:
        repo = tmp_path / "toggle_repo"
        ops = repo / ".ops"
        ops.mkdir(parents=True)
        (ops / "fractalpus.json").write_text(
            json.dumps({"safety_rails": {"block_force_push": False}}),
            encoding="utf-8",
        )
        assert guard_universal_safety.evaluate_command("git push --force origin feat/x", cwd=str(repo)) == {
            "decision": "allow"
        }

        # Subprocess Antigravity deny
        _, ag_deny = _run_hook_cli(
            "guard_universal_safety.py",
            {"cwd": str(tmp_path), "toolCall": {"args": {"CommandLine": "git push origin main"}}},
        )
        assert ag_deny["decision"] == "deny"

        # Subprocess Codex deny & allow ({})
        _, cx_deny = _run_hook_cli(
            "guard_universal_safety.py",
            {"cwd": str(tmp_path), "tool_input": {"command": "pkill -9 python"}},
        )
        assert cx_deny["hookSpecificOutput"]["permissionDecision"] == "deny"

        _, cx_allow = _run_hook_cli(
            "guard_universal_safety.py",
            {"cwd": str(tmp_path), "input": {"command": "git status"}},
        )
        assert cx_allow == {"decision": "allow"}

        _, bad_out = _run_hook_cli("guard_universal_safety.py", "{broken")
        assert bad_out == {}

        self_test = subprocess.run(
            [sys.executable, "-B", str(HOOKS_DIR / "guard_universal_safety.py"), "--self-test"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert self_test.returncode == 0 and "PASS:" in self_test.stdout


# =============================================================================
# 3. hooks/pcp_recovery_hook.py
# =============================================================================


class TestPcpRecoveryHook:
    def test_idle_checkpoint_escalation_debounce_and_replacement(self, tmp_path: Path) -> None:
        repo = tmp_path / "pcp_repo"
        (repo / ".ops" / "pcp").mkdir(parents=True)
        (repo / ".ops" / "pcp" / "project.md").write_text(
            "## Project Overlay\n- Strict evidence first.\n",
            encoding="utf-8",
        )
        art = tmp_path / "art"
        tr = tmp_path / "transcript.jsonl"
        cid = "cid-e2e-pcp"

        pcp_engine.mint_shift_card(
            conversation_id=cid,
            level="L1",
            role="coordinator",
            slot="l1_e2e_slot",
            parent_conversation_id="cid-parent",
            workspace_root=repo,
            custom_pins=["Keep pin breadcrumb alive"],
            strict_index=True,
        )

        # Missing transcriptPath or nonexistent file -> {}
        assert pcp_recovery_hook.handle_pre_invocation({"conversationId": cid}) == {}
        assert pcp_recovery_hook.handle_pre_invocation({
            "conversationId": cid,
            "transcriptPath": str(tmp_path / "missing.jsonl"),
        }) == {}

        # Prose mentioning compaction + RUNNING checkpoint -> O(1) idle {}
        tr.write_text(
            json.dumps({"step_index": 1, "source": "USER", "type": "USER_INPUT", "content": "CHECKPOINT compaction"}) + "\n"
            + json.dumps({"step_index": 2, "source": "SYSTEM", "type": "CHECKPOINT", "status": "RUNNING", "content": "..."}) + "\n",
            encoding="utf-8",
        )
        payload = {
            "conversationId": cid,
            "transcriptPath": str(tr),
            "artifactDirectoryPath": str(art),
            "cwd": str(repo),
            "invocationNum": 0,
            "initialNumSteps": 2,
        }
        assert pcp_recovery_hook.handle_pre_invocation(payload) == {}
        # Second identical idle scan stays {}
        assert pcp_recovery_hook.handle_pre_invocation(payload) == {}

        # CHECKPOINT #1 (mid-turn invocationNum > 0) -> injects DRY PCP without rotation trigger
        with tr.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 100,
                "source": "SYSTEM",
                "type": "CHECKPOINT",
                "status": "DONE",
                "content": "# Resuming",
            }) + "\n")
        r1 = pcp_recovery_hook.handle_pre_invocation(dict(payload, invocationNum=3, initialNumSteps=101))
        assert r1["terminationBehavior"] == ""
        msg1 = r1["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "level=L1 | role=coordinator" in msg1
        assert "Keep pin breadcrumb alive" in msg1
        assert "Strict evidence first." in msg1
        assert "[SHIFT_ROTATION_TRIGGER]" not in msg1

        # Subsequent turns debounce to {}
        assert pcp_recovery_hook.handle_pre_invocation(dict(payload, invocationNum=4, initialNumSteps=102)) == {}
        assert pcp_recovery_hook.handle_pre_invocation(dict(payload, invocationNum=0, initialNumSteps=103)) == {}

        # CHECKPOINT #2 -> injects DRY PCP + [SHIFT_ROTATION_TRIGGER]
        with tr.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 220,
                "source": "SYSTEM",
                "type": "CHECKPOINT",
                "status": "DONE",
                "content": "# Resuming 2",
            }) + "\n")
        r2 = pcp_recovery_hook.handle_pre_invocation(dict(payload, invocationNum=0, initialNumSteps=221))
        msg2 = r2["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "[SHIFT_ROTATION_TRIGGER]" in msg2
        assert "Excellent work. Your shift is over. The mission continues." in msg2

        # Debounce after CHECKPOINT #2
        assert pcp_recovery_hook.handle_pre_invocation(dict(payload, invocationNum=1, initialNumSteps=222)) == {}

        # Transcript truncation & replacement with lower step_index re-fires cleanly
        tr.write_text(
            json.dumps({"step_index": 15, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "fresh"}) + "\n",
            encoding="utf-8",
        )
        r3 = pcp_recovery_hook.handle_pre_invocation(dict(payload, invocationNum=0, initialNumSteps=16))
        msg3 = r3["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "checkpoint_step=15" in msg3

    def test_custom_rotation_threshold_and_subprocess_cli(self, tmp_path: Path) -> None:
        repo = tmp_path / "rot_repo"
        ops = repo / ".ops"
        ops.mkdir(parents=True)
        (ops / "fractalpus.json").write_text(
            json.dumps({"shift_budgets": {"pcp_rotation_compactions": 3}}),
            encoding="utf-8",
        )
        art = tmp_path / "art_rot"
        tr = tmp_path / "tr_rot.jsonl"
        cid = "cid-e2e-rot3"
        pcp_engine.mint_shift_card(
            conversation_id=cid,
            level="L2",
            role="builder",
            slot="l2_rot",
            workspace_root=repo,
            strict_index=True,
        )
        base = {
            "conversationId": cid,
            "transcriptPath": str(tr),
            "artifactDirectoryPath": str(art),
            "cwd": str(repo),
            "invocationNum": 0,
            "initialNumSteps": 10,
        }

        # CP#1 via subprocess
        tr.write_text(
            json.dumps({"step_index": 10, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE"}) + "\n",
            encoding="utf-8",
        )
        _, r1 = _run_hook_cli("pcp_recovery_hook.py", base, cwd=repo)
        assert "[SHIFT_ROTATION_TRIGGER]" not in r1["injectSteps"][0]["systemMessage"]["systemMessage"]

        # Debounce via subprocess
        _, d1 = _run_hook_cli("pcp_recovery_hook.py", base, cwd=repo)
        assert d1 == {}

        # CP#2 does NOT escalate because threshold is 3
        with tr.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 20, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE"}) + "\n")
        _, r2 = _run_hook_cli("pcp_recovery_hook.py", base, cwd=repo)
        assert "[SHIFT_ROTATION_TRIGGER]" not in r2["injectSteps"][0]["systemMessage"]["systemMessage"]

        # CP#3 DOES escalate
        with tr.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 30, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE"}) + "\n")
        _, r3 = _run_hook_cli("pcp_recovery_hook.py", base, cwd=repo)
        assert "[SHIFT_ROTATION_TRIGGER]" in r3["injectSteps"][0]["systemMessage"]["systemMessage"]

        _, empty_out = _run_hook_cli("pcp_recovery_hook.py", "", cwd=repo)
        assert empty_out == {}
        _, bad_out = _run_hook_cli("pcp_recovery_hook.py", "not-json", cwd=repo)
        assert bad_out == {}

        self_test = subprocess.run(
            [sys.executable, "-B", str(HOOKS_DIR / "pcp_recovery_hook.py"), "--self-test"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert self_test.returncode == 0 and "PASS:" in self_test.stdout


# =============================================================================
# 4. hooks/shift_staleness_guard.py
# =============================================================================


class TestShiftStalenessGuard:
    def test_evaluate_staleness_matrix(self) -> None:
        th = {
            "yellow_steps": 160.0,
            "red_steps": 280.0,
            "yellow_transcript_mb": 4.0,
            "red_transcript_mb": 10.0,
            "red_compactions": 4.0,
        }
        # Green baseline (including huge wall-clock age)
        lvl, reasons = shift_staleness_guard.evaluate_staleness(
            initial_num_steps=50,
            transcript_stats={"size_mb": 1.0, "age_hours": 72.0, "compactions": 2.0},
            thresholds=th,
        )
        assert lvl == "green" and reasons == []

        # Step Yellow / Red
        lvl_sy, r_sy = shift_staleness_guard.evaluate_staleness(
            initial_num_steps=160,
            transcript_stats={"size_mb": 0.5, "age_hours": 0.1, "compactions": 0.0},
            thresholds=th,
        )
        assert lvl_sy == "yellow" and any("steps=160" in r for r in r_sy)

        lvl_sr, r_sr = shift_staleness_guard.evaluate_staleness(
            initial_num_steps=280,
            transcript_stats={"size_mb": 0.5, "age_hours": 0.1, "compactions": 0.0},
            thresholds=th,
        )
        assert lvl_sr == "red" and any("steps=280" in r for r in r_sr)

        # Transcript byte-size Yellow / Red
        lvl_ty, r_ty = shift_staleness_guard.evaluate_staleness(
            initial_num_steps=10,
            transcript_stats={"size_mb": 4.0, "age_hours": 0.1, "compactions": 0.0},
            thresholds=th,
        )
        assert lvl_ty == "yellow" and any("transcript=4.0MB" in r for r in r_ty)

        lvl_tr, r_tr = shift_staleness_guard.evaluate_staleness(
            initial_num_steps=10,
            transcript_stats={"size_mb": 10.0, "age_hours": 0.1, "compactions": 0.0},
            thresholds=th,
        )
        assert lvl_tr == "red" and any("transcript=10.0MB" in r for r in r_tr)

        # Compaction ceiling: 3 stays green (owned by pcp_recovery_hook), 4 triggers hard Red
        lvl_c3, _ = shift_staleness_guard.evaluate_staleness(
            initial_num_steps=10,
            transcript_stats={"size_mb": 0.5, "age_hours": 0.1, "compactions": 3.0},
            thresholds=th,
        )
        assert lvl_c3 == "green"

        lvl_c4, r_c4 = shift_staleness_guard.evaluate_staleness(
            initial_num_steps=10,
            transcript_stats={"size_mb": 0.5, "age_hours": 0.1, "compactions": 4.0},
            thresholds=th,
        )
        assert lvl_c4 == "red" and any("compactions=4" in r for r in r_c4)

    def test_transitions_age_immunity_debounce_and_custom_budgets(self, tmp_path: Path) -> None:
        art = tmp_path / "art_stale"
        tr = tmp_path / "tr_stale.jsonl"
        tr.write_text(
            "".join(
                json.dumps({"step_index": i * 10, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE"}) + "\n"
                for i in range(1, 3)
            ),
            encoding="utf-8",
        )
        t0 = time.time()

        # Green even with 2 checkpoints & 48h wall-clock elapsed time
        assert shift_staleness_guard.handle_pre_invocation({
            "invocationNum": 0,
            "initialNumSteps": 20,
            "conversationId": "c-stale",
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
            "cwd": str(tmp_path),
        }, now=t0) == {}
        assert shift_staleness_guard.handle_pre_invocation({
            "invocationNum": 0,
            "initialNumSteps": 25,
            "conversationId": "c-stale",
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
            "cwd": str(tmp_path),
        }, now=t0 + 48.0 * 3600) == {}

        # Mid-turn invocationNum > 0 is ignored even above red_steps
        assert shift_staleness_guard.handle_pre_invocation({
            "invocationNum": 2,
            "initialNumSteps": 500,
            "conversationId": "c-stale",
            "artifactDirectoryPath": str(art),
            "cwd": str(tmp_path),
        }, now=t0 + 48.1 * 3600) == {}

        # Yellow via steps, then debounced
        ry = shift_staleness_guard.handle_pre_invocation({
            "invocationNum": 0,
            "initialNumSteps": 165,
            "conversationId": "c-stale",
            "artifactDirectoryPath": str(art),
            "cwd": str(tmp_path),
        }, now=t0 + 48.2 * 3600)
        assert "YELLOW" in ry["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert shift_staleness_guard.handle_pre_invocation({
            "invocationNum": 0,
            "initialNumSteps": 180,
            "conversationId": "c-stale",
            "artifactDirectoryPath": str(art),
            "cwd": str(tmp_path),
        }, now=t0 + 48.3 * 3600) == {}

        # Red escalation via steps, then debounced (and stays silent even if steps drop)
        rr = shift_staleness_guard.handle_pre_invocation({
            "invocationNum": 0,
            "initialNumSteps": 290,
            "conversationId": "c-stale",
            "artifactDirectoryPath": str(art),
            "cwd": str(tmp_path),
        }, now=t0 + 48.4 * 3600)
        assert "RED" in rr["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert shift_staleness_guard.handle_pre_invocation({
            "invocationNum": 0,
            "initialNumSteps": 310,
            "conversationId": "c-stale",
            "artifactDirectoryPath": str(art),
            "cwd": str(tmp_path),
        }, now=t0 + 48.5 * 3600) == {}
        assert shift_staleness_guard.handle_pre_invocation({
            "invocationNum": 0,
            "initialNumSteps": 100,
            "conversationId": "c-stale",
            "artifactDirectoryPath": str(art),
            "cwd": str(tmp_path),
        }, now=t0 + 48.6 * 3600) == {}

        # Custom transcript size & compaction budgets via .ops/fractalpus.json
        repo = tmp_path / "custom_stale_repo"
        ops = repo / ".ops"
        ops.mkdir(parents=True)
        (ops / "fractalpus.json").write_text(
            json.dumps({
                "shift_budgets": {
                    "yellow_transcript_mb": 0.01,
                    "red_transcript_mb": 0.02,
                    "red_compactions": 2,
                }
            }),
            encoding="utf-8",
        )
        big_tr = tmp_path / "big_tr.jsonl"
        big_tr.write_text("x" * 25_000 + "\n", encoding="utf-8")  # ~0.024 MB >= 0.02 MB
        _, sub_red = _run_hook_cli(
            "shift_staleness_guard.py",
            {
                "invocationNum": 0,
                "initialNumSteps": 5,
                "conversationId": "c-size-red",
                "artifactDirectoryPath": str(tmp_path / "art_size"),
                "transcriptPath": str(big_tr),
                "cwd": str(repo),
            },
            cwd=repo,
        )
        assert "RED" in sub_red["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "transcript=" in sub_red["injectSteps"][0]["systemMessage"]["systemMessage"]

        # Subprocess custom red_compactions=2 trigger
        cp_tr = tmp_path / "cp2_tr.jsonl"
        cp_tr.write_text(
            json.dumps({"step_index": 10, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE"}) + "\n"
            + json.dumps({"step_index": 20, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE"}) + "\n",
            encoding="utf-8",
        )
        _, cp_red = _run_hook_cli(
            "shift_staleness_guard.py",
            {
                "invocationNum": 0,
                "initialNumSteps": 5,
                "conversationId": "c-cp-red",
                "artifactDirectoryPath": str(tmp_path / "art_cp"),
                "transcriptPath": str(cp_tr),
                "cwd": str(repo),
            },
            cwd=repo,
        )
        assert "compactions=2 >= 2" in cp_red["injectSteps"][0]["systemMessage"]["systemMessage"]

        # Empty/invalid stdin fails open to {}
        _, empty_out = _run_hook_cli("shift_staleness_guard.py", "", cwd=repo)
        assert empty_out == {}
        _, bad_out = _run_hook_cli("shift_staleness_guard.py", "{bad", cwd=repo)
        assert bad_out == {}

        self_test = subprocess.run(
            [sys.executable, "-B", str(HOOKS_DIR / "shift_staleness_guard.py"), "--self-test"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert self_test.returncode == 0 and "PASS:" in self_test.stdout
