"""Wave 7 guard & contract test suite (Mode A L3 `l3_guard`, Epic #110 / Sub-Issues #112, #113).

Pure `tmp_path`, MIT-clean. Mixes real-subprocess stdin/stdout E2E checks with targeted in-process
unit checks of `hooks/fractal_topology_guard.py`, `hooks/session_start.py`, and
`hooks/pcp_recovery_hook.py`.

Covers:
  1. Immutable `contract.sha256` lock (+ L1/L0 unlock tokens with Reason + Expiry)
  2. Strict 4-tier L2 enforcement (soft_limit 0 / 2, native `swarm add` block, nudge compat)
  3. 1-line PreInvocation pulse vs expanded reminders
  4. `session_start.py` native `fractalpus` CLI strings + `--self-test`
  5. Astra P1-B3 fresher L2 sidecar beats stale primary
  6. Astra P1-B6 cross-process RMW serialization + Windows `os.replace` retry
  7. Astra P2 hardening (L4 regex exclusions / bypasses, `\\\\?\\` prefixes, `hooks.json` portability)
  8. Wave 6F regression smoke (leaf-worker inheritance, fail-closed missing apply_patch target)
  9. `pcp_recovery_hook` deterministic compaction sidecar flush, P1-B2/B4/B5/B6 & P2 edge cases (#113)
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS_DIR = REPO_ROOT / "hooks"
SCRIPTS_DIR = REPO_ROOT / "scripts"
HOOKS_JSON = REPO_ROOT / "hooks.json"

for _p in (str(SCRIPTS_DIR), str(HOOKS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import fractal_topology_guard as guard  # noqa: E402
import pcp_engine  # noqa: E402
import pcp_recovery_hook as hook  # noqa: E402

SHA = "a" * 64
PULSE_L2 = "[FRACTAL-TOPOLOGY GUARD] L2 | GREEN | >=11 files: launch-one --level L3 | 1-10 files: launch-sniper --sniper-file <f>"


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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


# --------------------------------------------------------------------------- helpers


def _sub(
    script: str,
    payload: dict[str, Any] | str,
    *,
    cwd: Path,
    args: list[str] | None = None,
) -> dict[str, Any]:
    env = dict(os.environ)
    env["PLUGIN_ROOT"] = str(REPO_ROOT)
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    proc = subprocess.run(
        [sys.executable, "-B", str(HOOKS_DIR / script), *(args or [])],
        input=raw.encode("utf-8"),
        cwd=str(cwd),
        env=env,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    out = proc.stdout.decode("utf-8", errors="replace").strip()
    assert out
    return json.loads(out)


def _topo(repo: Path, topology: dict[str, Any]) -> None:
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    (ops / "fractalpus.json").write_text(json.dumps({"topology": topology}), encoding="utf-8")


def _mk_repo(tmp_path: Path, name: str = "repo", topology: dict[str, Any] | None = None) -> Path:
    repo = tmp_path / name
    repo.mkdir()
    if topology is not None:
        _topo(repo, topology)
    return repo


def _call(repo: Path, level: str, tool: str, args: dict[str, Any], **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"cwd": str(repo), "level": level, "toolCall": {"name": tool, "args": args}}
    payload.update(extra)
    return guard.handle_payload(payload)


def _edit(repo: Path, level: str, rel: str, tool: str = "edit_file", **extra: Any) -> dict[str, Any]:
    return _call(repo, level, tool, {"Path": str(repo / rel)}, **extra)


def _msg(res: dict[str, Any]) -> str:
    return res["injectSteps"][0]["systemMessage"]["systemMessage"]


def _future(hours: float = 1.0) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pin(repo: Path, rels: list[str], where: str = "root") -> Path:
    if where == "root":
        mf = repo / "contract.sha256"
    else:
        (repo / ".ops").mkdir(exist_ok=True)
        mf = repo / ".ops" / "contract.sha256"
    mf.write_text("".join(f"{SHA}  {r}\n" for r in rels), encoding="utf-8")
    return mf


def _state(art: Path) -> dict[str, Any]:
    return json.loads((art / "scratch" / ".topology_l2_state.json").read_text(encoding="utf-8-sig"))


# =========================================================================== 1. contract lock


class TestContractLock:
    @pytest.mark.parametrize("where", ["root", "ops"])
    @pytest.mark.parametrize("level", ["L0", "L1", "L2", "L3", "worker"])
    def test_pinned_denied_unpinned_allowed(self, tmp_path: Path, where: str, level: str) -> None:
        repo = _mk_repo(tmp_path, topology={"l2_enforce_mode": "off"})
        _pin(repo, ["src/pinned.py"], where)
        res = _edit(repo, level, "src/pinned.py")
        assert res["decision"] == "deny"
        assert "IMMUTABLE CONTRACT LOCK" in res["reason"]
        if level in ("L2", "L3", "worker"):
            assert _edit(repo, level, "src/free.py") == {"decision": "allow"}

    def test_pinned_denied_via_subprocess_e2e(self, tmp_path: Path) -> None:
        repo = _mk_repo(tmp_path)
        _pin(repo, ["src/pinned.py"])
        res = _sub(
            "fractal_topology_guard.py",
            {"cwd": str(repo), "level": "L3",
             "toolCall": {"name": "write_file", "args": {"Path": str(repo / "src" / "pinned.py")}}},
            cwd=repo,
        )
        assert res["decision"] == "deny" and "IMMUTABLE CONTRACT LOCK" in res["reason"]
        ok = _sub(
            "fractal_topology_guard.py",
            {"cwd": str(repo), "level": "L3",
             "toolCall": {"name": "write_file", "args": {"Path": str(repo / "src" / "free.py")}}},
            cwd=repo,
        )
        assert ok == {"decision": "allow"}

    def test_manifest_itself_pinned(self, tmp_path: Path) -> None:
        repo = _mk_repo(tmp_path)
        _pin(repo, ["contract.sha256"])
        assert _edit(repo, "L3", "contract.sha256")["decision"] == "deny"

    @pytest.mark.parametrize(
        "token,expected_detail",
        [
            ({"unlocked_by": "L1", "Expiry": "FUTURE"}, "Reason"),
            ({"unlocked_by": "L1", "Reason": "   ", "Expiry": "FUTURE"}, "Reason"),
            ({"unlocked_by": "L1", "Reason": "why"}, "Expiry"),
            ({"unlocked_by": "L1", "Reason": "why", "Expiry": "not-a-date"}, "Expiry"),
            ({"unlocked_by": "L1", "Reason": "why", "Expiry": "2099-01-01T00:00:00"}, "Expiry"),  # naive
            ({"unlocked_by": "L1", "Reason": "why", "Expiry": "2000-01-01T00:00:00Z"}, "expired"),
            ({"unlocked_by": "L2", "Reason": "why", "Expiry": "FUTURE"}, "L0/L1"),
            ({"unlocked_by": "worker", "Reason": "why", "Expiry": "FUTURE"}, "L0/L1"),
            ({"Reason": "why", "Expiry": "FUTURE"}, "L0/L1"),
        ],
    )
    def test_invalid_unlock_tokens_denied(
        self, tmp_path: Path, token: dict[str, Any], expected_detail: str
    ) -> None:
        repo = _mk_repo(tmp_path)
        _pin(repo, ["src/pinned.py"])
        token = {k: (_future() if v == "FUTURE" else v) for k, v in token.items()}
        token["path"] = "src/pinned.py"
        res = _edit(repo, "L3", "src/pinned.py", contractUnlock=token)
        assert res["decision"] == "deny"
        assert expected_detail in res["reason"]

    def test_corrupt_unlock_sidecar_denied(self, tmp_path: Path) -> None:
        repo = _mk_repo(tmp_path)
        _pin(repo, ["src/pinned.py"])
        (repo / ".ops" / "contract_unlock.json").parent.mkdir(exist_ok=True)
        (repo / ".ops" / "contract_unlock.json").write_text("{not json", encoding="utf-8")
        res = _edit(repo, "L3", "src/pinned.py")
        assert res["decision"] == "deny"
        assert "corrupt unlock JSON" in res["reason"]

    @pytest.mark.parametrize("authority", ["L1", "L0", "l1"])
    def test_valid_payload_unlock_allows(self, tmp_path: Path, authority: str) -> None:
        repo = _mk_repo(tmp_path, topology={"l2_enforce_mode": "off"})
        _pin(repo, ["src/pinned.py"])
        token = {"path": "src/pinned.py", "unlocked_by": authority, "Reason": "rotate", "Expiry": _future()}
        assert _edit(repo, "L3", "src/pinned.py", contractUnlock=token) == {"decision": "allow"}
        # token is path-scoped
        _pin(repo, ["src/pinned.py", "src/other.py"])
        assert _edit(repo, "L3", "src/other.py", contractUnlock=token)["decision"] == "deny"

    def test_valid_sidecar_unlock_allows_and_wildcard(self, tmp_path: Path) -> None:
        repo = _mk_repo(tmp_path)
        _pin(repo, ["src/pinned.py"])
        ops = repo / ".ops"
        ops.mkdir(exist_ok=True)
        (ops / "contract_unlock.json").write_text(
            json.dumps({"path": "src/pinned.py", "level": "L1", "reason": "r", "expiry": _future()}),
            encoding="utf-8",
        )
        assert _edit(repo, "L3", "src/pinned.py") == {"decision": "allow"}
        (ops / "contract_unlock.json").write_text(
            json.dumps([{"path": "*", "authorized_by": "L0", "Reason": "r", "Expiry": _future(2)}]),
            encoding="utf-8",
        )
        assert _edit(repo, "L3", "src/pinned.py") == {"decision": "allow"}

    def test_apply_patch_on_pinned_path_denied(self, tmp_path: Path) -> None:
        repo = _mk_repo(tmp_path)
        _pin(repo, ["src/pinned.py"])
        patch = "\n".join(["*** Begin Patch", "*** Update File: src/pinned.py", "*** End Patch"])
        res = _call(repo, "L3", "apply_patch", {"patch": patch})
        assert res["decision"] == "deny" and "IMMUTABLE CONTRACT LOCK" in res["reason"]
        mixed = "\n".join(
            ["*** Begin Patch", "*** Update File: src/free.py", "*** Update File: src/pinned.py", "*** End Patch"]
        )
        assert _call(repo, "L3", "apply_patch", {"patch": mixed})["decision"] == "deny"

    def test_extended_length_prefixed_pinned_path_denied(self, tmp_path: Path) -> None:
        repo = _mk_repo(tmp_path)
        _pin(repo, ["src/pinned.py"])
        raw = "\\\\?\\" + str(repo / "src" / "pinned.py")
        res = _call(repo, "L3", "edit_file", {"Path": raw})
        assert res["decision"] == "deny" and "IMMUTABLE CONTRACT LOCK" in res["reason"]

    @pytest.mark.parametrize("level", ["L0", "L1"])
    def test_pinned_coordinator_path_denied_without_unlock(self, tmp_path: Path, level: str) -> None:
        repo = _mk_repo(tmp_path)
        (repo / ".ops").mkdir()
        _pin(repo, [".ops/plan.md"])
        res = _edit(repo, level, ".ops/plan.md")
        assert res["decision"] == "deny"
        assert "IMMUTABLE CONTRACT LOCK" in res["reason"]
        token = {"path": ".ops/plan.md", "unlocked_by": "L1", "Reason": "r", "Expiry": _future()}
        assert _edit(repo, level, ".ops/plan.md", contractUnlock=token) == {"decision": "allow"}


# =========================================================================== 2. strict L2 tiers


class TestStrictL2Tiers:
    def test_soft_limit_zero_blocks_very_first_edit_even_with_sniper(self, tmp_path: Path) -> None:
        repo = _mk_repo(tmp_path, topology={"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 0})
        art = tmp_path / "art0"
        res = _edit(repo, "L2", "src/a.py", artifactDirectoryPath=str(art), sniper=True)
        assert res == {"decision": "allow"}

        hook_res = _edit(repo, "L2", "hooks/x.py", artifactDirectoryPath=str(art), sniper=True)
        assert hook_res["decision"] == "deny"

        art_nonsniper = tmp_path / "art0_nonsniper"
        nonsniper_res = _edit(repo, "L2", "src/b.py", artifactDirectoryPath=str(art_nonsniper))
        assert nonsniper_res["decision"] == "deny"
        assert "l2_direct_edit_soft_limit=0" in nonsniper_res["reason"]
        assert "fractalpus bus launch-one --level L3" in nonsniper_res["reason"]
        assert (
            not (art_nonsniper / "scratch" / ".topology_l2_state.json").exists()
            or _state(art_nonsniper)["edited_files"] == []
        )

    def test_soft_limit_zero_blocks_even_after_delegation(self, tmp_path: Path) -> None:
        repo = _mk_repo(tmp_path, topology={"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 0})
        art = tmp_path / "art0b"
        # In strict mode, invoke_subagent does NOT count as an L3 delegation.
        sub = _call(repo, "L2", "invoke_subagent", {"Role": "Builder"}, artifactDirectoryPath=str(art))
        assert sub == {"decision": "allow"}
        state_path = art / "scratch" / ".topology_l2_state.json"
        assert not state_path.exists() or _state(art)["l3_delegations"] == 0
        # Only org_bus --level L3 launch counts toward l3_delegations.
        deleg = _call(
            repo,
            "L2",
            "run_command",
            {"CommandLine": "fractalpus bus launch-one --level L3 --role builder"},
            artifactDirectoryPath=str(art),
        )
        assert deleg == {"decision": "allow"}
        assert _state(art)["l3_delegations"] >= 1
        res = _edit(repo, "L2", "src/a.py", artifactDirectoryPath=str(art))
        assert res["decision"] == "deny"
        assert "soft_limit=0" in res["reason"]

    def test_soft_limit_zero_subprocess_e2e(self, tmp_path: Path) -> None:
        repo = _mk_repo(tmp_path, topology={"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 0})
        allow_res = _sub(
            "fractal_topology_guard.py",
            {"cwd": str(repo), "level": "L2", "artifactDirectoryPath": str(tmp_path / "e2e_art"), "sniper": True,
             "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "a.py")}}},
            cwd=repo,
        )
        assert allow_res["decision"] == "allow"

        deny_res = _sub(
            "fractal_topology_guard.py",
            {"cwd": str(repo), "level": "L2", "artifactDirectoryPath": str(tmp_path / "e2e_art_nonsniper"),
             "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "b.py")}}},
            cwd=repo,
        )
        assert deny_res["decision"] == "deny"
        assert "l2_direct_edit_soft_limit=0" in deny_res["reason"]

    def test_soft_limit_zero_still_allows_coordinator_paths(self, tmp_path: Path) -> None:
        repo = _mk_repo(tmp_path, topology={"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 0})
        assert _edit(repo, "L2", ".ops/plan.md", artifactDirectoryPath=str(tmp_path / "a")) == {
            "decision": "allow"
        }

    def test_soft_limit_two_allows_first_blocks_second(self, tmp_path: Path) -> None:
        repo = _mk_repo(tmp_path, topology={"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 2})
        art = str(tmp_path / "art2")
        assert _edit(repo, "L2", "src/a.py", artifactDirectoryPath=art) == {"decision": "allow"}
        res = _edit(repo, "L2", "src/b.py", artifactDirectoryPath=art)
        assert res["decision"] == "deny"
        assert "STRICT L2->L3 BLOCK" in res["reason"]

    def test_strict_denies_l2_swarm_add_with_launch_one_hint(self, tmp_path: Path) -> None:
        repo = _mk_repo(tmp_path, topology={"l2_enforce_mode": "strict"})
        art = tmp_path / "art_sw"
        res = _call(repo, "L2", "swarm", {"action": "add", "name": "l3-impl"}, artifactDirectoryPath=str(art))
        assert res["decision"] == "deny"
        assert "fractalpus bus launch-one --level L3" in res["reason"]
        assert "--auto-role-layer" in res["reason"]
        # Non-add swarm actions stay allowed
        assert _call(repo, "L2", "swarm", {"action": "status"}, artifactDirectoryPath=str(art)) == {
            "decision": "allow"
        }

    def test_strict_allows_invoke_subagent_and_launch_one(self, tmp_path: Path) -> None:
        repo = _mk_repo(tmp_path, topology={"l2_enforce_mode": "strict"})
        art = tmp_path / "art_ok"
        # Read-only TypeName="research" is allowed at L2, but does NOT count as l3_delegations in strict mode.
        assert _call(
            repo,
            "L2",
            "invoke_subagent",
            {"TypeName": "research", "Role": "Independent Skeptic"},
            artifactDirectoryPath=str(art),
        ) == {"decision": "allow"}
        state_path = art / "scratch" / ".topology_l2_state.json"
        assert not state_path.exists() or (_state(art)["l3_delegations"] == 0 and _state(art)["verifier_spawned"] is False)
        # TypeName="self" and non-read-only writers are hard-denied at L2.
        for bad_type in ("self", "coder"):
            denied = _call(
                repo,
                "L2",
                "invoke_subagent",
                {"TypeName": bad_type, "Role": "Builder"},
                artifactDirectoryPath=str(art),
            )
            assert denied["decision"] == "deny", bad_type
            assert "HARD BLOCK" in denied["reason"]
            assert f'TypeName="{bad_type}"' in denied["reason"]
        # org_bus launch-one --level L3 is allowed and tracks l3_delegations / verifier_spawned.
        cmd = "fractalpus bus launch-one --level L3 --role builder --auto-role-layer"
        assert _call(repo, "L2", "run_command", {"CommandLine": cmd}, artifactDirectoryPath=str(art)) == {
            "decision": "allow"
        }
        st = _state(art)
        assert st["l3_delegations"] == 1
        assert st["verifier_spawned"] is False
        verif = "fractalpus bus launch-one --level L3 --role verifier"
        art2 = tmp_path / "art_ok2"
        assert _call(repo, "L2", "run_command", {"CommandLine": verif}, artifactDirectoryPath=str(art2)) == {
            "decision": "allow"
        }
        st2 = _state(art2)
        assert st2["l3_delegations"] == 1
        assert st2["verifier_spawned"] is True

    def test_l3_keeps_full_authority_in_strict(self, tmp_path: Path) -> None:
        repo = _mk_repo(tmp_path, topology={"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 0})
        for lvl in ("L3", "l3"):
            assert _call(repo, lvl, "swarm", {"action": "add", "name": "sub"}) == {"decision": "allow"}
            assert _call(repo, lvl, "invoke_subagent", {"Role": "Verifier"}) == {"decision": "allow"}
            assert _edit(repo, lvl, "src/a.py") == {"decision": "allow"}
            assert _edit(repo, lvl, "src/b.py") == {"decision": "allow"}

    def test_nudge_mode_backwards_compatible(self, tmp_path: Path) -> None:
        repo = _mk_repo(
            tmp_path,
            topology={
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
        art = tmp_path / "art_nudge"
        assert _call(repo, "L2", "swarm", {"action": "add", "name": "w"}, artifactDirectoryPath=str(art)) == {
            "decision": "allow"
        }
        assert _state(art)["l3_delegations"] == 1
        art2 = str(tmp_path / "art_nudge2")
        assert _edit(repo, "L2", "src/a.py", artifactDirectoryPath=art2) == {"decision": "allow"}
        assert _edit(repo, "L2", "tests/test_a.py", artifactDirectoryPath=art2) == {"decision": "allow"}
        assert _state(Path(art2))["pending_nudge"] is True
        assert "NUDGE" in _msg(
            guard.handle_payload(
                {"cwd": str(repo), "level": "L2", "artifactDirectoryPath": art2, "invocationNum": 1}
            )
        )

    @pytest.mark.parametrize("level", ["L0", "L1"])
    def test_l0_l1_swarm_add_always_denied(self, tmp_path: Path, level: str) -> None:
        repo = _mk_repo(tmp_path, topology={"l2_enforce_mode": "nudge"})
        assert _call(repo, level, "swarm", {"action": "add", "name": "w"})["decision"] == "deny"


# =========================================================================== 3. pulse vs reminder


class TestPreInvocationPulse:
    @pytest.mark.parametrize("level", ["L0", "L1", "L2"])
    def test_normal_inv0_is_single_line(self, tmp_path: Path, level: str) -> None:
        repo = _mk_repo(tmp_path)
        res = guard.handle_payload(
            {"cwd": str(repo), "level": level, "invocationNum": 0,
             "artifactDirectoryPath": str(tmp_path / "pulse_art")}
        )
        m = _msg(res)
        assert "\n" not in m and "\r" not in m
        assert m.startswith(f"[FRACTAL-TOPOLOGY GUARD] {level} | GREEN | ")
        assert res["terminationBehavior"] == ""
        if level == "L2":
            assert m == PULSE_L2

    @pytest.mark.parametrize("level", ["L0", "L1", "L2"])
    def test_inv1_is_silent(self, tmp_path: Path, level: str) -> None:
        repo = _mk_repo(tmp_path)
        assert guard.handle_payload(
            {"cwd": str(repo), "level": level, "invocationNum": 1,
             "artifactDirectoryPath": str(tmp_path / "silent_art")}
        ) == {}

    @pytest.mark.parametrize("level", ["L0", "L1", "L2"])
    def test_post_compaction_is_expanded(self, tmp_path: Path, level: str) -> None:
        repo = _mk_repo(
            tmp_path,
            topology={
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
        res = guard.handle_payload(
            {"cwd": str(repo), "level": level, "invocationNum": 0, "postCompaction": True,
             "artifactDirectoryPath": str(tmp_path / "pc_art")}
        )
        m = _msg(res)
        assert "\n" in m
        assert "fractalpus bus launch-one" in m
        if level == "L2":
            assert "L2->L3 Decomposition Contract" in m
        else:
            assert f"Active caller level is {level}" in m and "fractalpus board" in m

    def test_pending_nudge_is_expanded(self, tmp_path: Path) -> None:
        repo = _mk_repo(
            tmp_path,
            topology={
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
        art = str(tmp_path / "pn_art")
        _edit(repo, "L2", "src/a.py", artifactDirectoryPath=art)
        _edit(repo, "L2", "tests/test_a.py", artifactDirectoryPath=art)
        assert _state(Path(art))["pending_nudge"] is True
        m = _msg(guard.handle_payload(
            {"cwd": str(repo), "level": "L2", "artifactDirectoryPath": art, "invocationNum": 1}
        ))
        assert "\n" in m
        assert "[FRACTAL-TOPOLOGY L2->L3 NUDGE]" in m
        assert "Mode A" in m and "Mode B" in m

    def test_pulse_subprocess_e2e(self, tmp_path: Path) -> None:
        repo = _mk_repo(tmp_path)
        res = _sub(
            "fractal_topology_guard.py",
            {"cwd": str(repo), "level": "L1", "invocationNum": 0},
            cwd=repo,
        )
        assert _msg(res) == "[FRACTAL-TOPOLOGY GUARD] L1 | GREEN | >=11 files: launch-one --level L2 | 1-10 files: launch-sniper --sniper-file <f>"


# =========================================================================== 4. session_start


class TestSessionStartNativeCli:
    def test_injection_uses_fractalpus_cli_only(self, tmp_path: Path) -> None:
        repo = _mk_repo(tmp_path)
        ops = repo / ".ops"
        ops.mkdir()
        (ops / "MISSION.json").write_text(
            json.dumps({
                "status": "active", "revision": 1, "scope_repo": str(repo), "superseded_by": None,
                "authorized_by": "tester", "updated_utc": "2026-12-18T00:00:00Z",
            }),
            encoding="utf-8",
        )
        (ops / "CURRENT.md").write_text("# Test Board\nAll green.\n", encoding="utf-8")
        res = _sub("session_start.py", {"cwd": str(repo), "workspacePaths": [str(repo)]}, cwd=repo)
        text = _msg(res)
        assert "fractalpus bus" in text
        assert "fractalpus board" in text
        assert "org_bus.py" not in text
        assert "gh_board.py" not in text

    def test_self_test_exits_zero(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-B", str(HOOKS_DIR / "session_start.py"), "--self-test"],
            capture_output=True,
            cwd=str(REPO_ROOT),
            check=False,
        )
        assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")


# =========================================================================== 5. fresher sidecar (B3)


class TestFresherSidecar:
    def test_freshness_key_ordering(self) -> None:
        key = guard._l2_state_freshness_key
        stale = {"edited_files": ["a"], "l3_delegations": 0, "verifier_spawned": False, "pending_nudge": False}
        fresh = {"edited_files": ["a"], "l3_delegations": 1, "verifier_spawned": False, "pending_nudge": False}
        assert key(fresh, 1) > key(stale, 10**18)  # state beats mtime
        assert key({"edited_files": ["a", "b"]}, 0) > key({"edited_files": ["a"], "l3_delegations": 9}, 99)
        assert key({"verifier_spawned": True}, 0) > key({"verifier_spawned": False}, 0)
        assert key(stale, 5) > key(stale, 4)
        assert key({"pending_nudge": True}, 3) > key({"pending_nudge": False}, 3)

    def test_load_prefers_fresher_temp_fallback_over_stale_primary(self, tmp_path: Path) -> None:
        cid = f"w7-b3-{uuid.uuid4().hex[:8]}"
        art = tmp_path / "art"
        (art / "scratch").mkdir(parents=True)
        payload = {"conversationId": cid, "artifactDirectoryPath": str(art)}
        primary = art / "scratch" / ".topology_l2_state.json"
        primary.write_text(json.dumps({"edited_files": ["src/a.py"], "l3_delegations": 0}), encoding="utf-8")
        temp = guard._l2_temp_state_path(payload)
        try:
            temp.write_text(
                json.dumps({"edited_files": ["src/a.py"], "l3_delegations": 2, "verifier_spawned": True}),
                encoding="utf-8",
            )
            loaded = guard._load_l2_state(payload)
            assert loaded["l3_delegations"] == 2 and loaded["verifier_spawned"] is True
        finally:
            temp.unlink(missing_ok=True)

    def test_subprocess_fresher_fallback_unblocks_strict_edit(self, tmp_path: Path) -> None:
        repo = _mk_repo(tmp_path, topology={"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 2})
        cid = f"w7-b3-sub-{uuid.uuid4().hex[:8]}"
        art = tmp_path / "art"
        (art / "scratch").mkdir(parents=True)
        payload_base = {"cwd": str(repo), "level": "L2", "conversationId": cid, "artifactDirectoryPath": str(art)}
        primary = art / "scratch" / ".topology_l2_state.json"
        primary.write_text(
            json.dumps({"edited_files": ["src/a.py"], "concern_buckets": ["code"], "l3_delegations": 0}),
            encoding="utf-8",
        )
        temp = guard._l2_temp_state_path(payload_base)
        edit = {"toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "b.py")}}}
        try:
            # control: stale primary alone -> strict block on 2nd file
            denied = _sub("fractal_topology_guard.py", {**payload_base, **edit}, cwd=repo)
            assert denied["decision"] == "deny"
            primary.write_text(
                json.dumps({"edited_files": ["src/a.py"], "concern_buckets": ["code"], "l3_delegations": 0}),
                encoding="utf-8",
            )
            temp.write_text(
                json.dumps({"edited_files": ["src/a.py"], "concern_buckets": ["code"], "l3_delegations": 1}),
                encoding="utf-8",
            )
            allowed = _sub("fractal_topology_guard.py", {**payload_base, **edit}, cwd=repo)
            assert allowed == {"decision": "allow"}
        finally:
            temp.unlink(missing_ok=True)


# =========================================================================== 6. RMW + os.replace retry (B6)


class TestRmwSerializationAndReplaceRetry:
    def test_threads_lose_no_increments(self, tmp_path: Path) -> None:
        payload = {"conversationId": "w7-threads", "artifactDirectoryPath": str(tmp_path / "art")}
        n_threads, per_thread = 4, 8

        def _inc(st: dict[str, Any]) -> tuple[bool, None]:
            st["l3_delegations"] = int(st.get("l3_delegations") or 0) + 1
            return True, None

        def _worker() -> None:
            for _ in range(per_thread):
                guard._modify_l2_state(payload, _inc)

        threads = [threading.Thread(target=_worker) for _ in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert _state(tmp_path / "art")["l3_delegations"] == n_threads * per_thread

    def test_subprocesses_lose_no_increments(self, tmp_path: Path) -> None:
        repo = _mk_repo(tmp_path, topology={"l2_enforce_mode": "nudge"})
        art = tmp_path / "art"
        env = dict(os.environ)
        env["PLUGIN_ROOT"] = str(REPO_ROOT)
        raw = json.dumps({
            "cwd": str(repo), "level": "L2", "artifactDirectoryPath": str(art),
            "toolCall": {"name": "invoke_subagent", "args": {"Role": "Builder"}},
        }).encode("utf-8")
        n = 6
        procs = [
            subprocess.Popen(
                [sys.executable, "-B", str(HOOKS_DIR / "fractal_topology_guard.py")],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=str(repo), env=env,
            )
            for _ in range(n)
        ]
        for p in procs:
            out, err = p.communicate(raw, timeout=120)
            assert p.returncode == 0, err.decode("utf-8", errors="replace")
            assert json.loads(out.decode("utf-8")) == {"decision": "allow"}
        assert _state(art)["l3_delegations"] == n

    def test_atomic_write_retries_transient_permission_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_replace = os.replace
        calls = {"n": 0}

        def flaky(src: Any, dst: Any) -> None:
            calls["n"] += 1
            if calls["n"] <= 3:
                raise PermissionError(13, "simulated transient sharing violation")
            real_replace(src, dst)

        monkeypatch.setattr(guard.os, "replace", flaky)
        target = tmp_path / "scratch" / "state.json"
        guard._atomic_write_json(target, {"l3_delegations": 5})
        assert calls["n"] == 4
        assert json.loads(target.read_text(encoding="utf-8")) == {"l3_delegations": 5}
        assert not list(target.parent.glob(".topo_l2_*.tmp"))

    def test_atomic_write_bounded_and_cleans_tmp(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = {"n": 0}

        def always_fail(src: Any, dst: Any) -> None:
            calls["n"] += 1
            raise PermissionError(13, "locked")

        monkeypatch.setattr(guard.os, "replace", always_fail)
        target = tmp_path / "scratch" / "state.json"
        with pytest.raises(PermissionError):
            guard._atomic_write_json(target, {"x": 1}, max_attempts=3)
        assert calls["n"] == 3
        assert not list(target.parent.glob(".topo_l2_*.tmp"))

    def test_save_state_survives_transient_replace_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_replace = os.replace
        calls = {"n": 0}

        def flaky(src: Any, dst: Any) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise PermissionError(13, "transient")
            real_replace(src, dst)

        monkeypatch.setattr(guard.os, "replace", flaky)
        payload = {"conversationId": "w7-retry", "artifactDirectoryPath": str(tmp_path / "art")}
        guard._save_l2_state(payload, {"l3_delegations": 3})
        assert _state(tmp_path / "art")["l3_delegations"] == 3


# =========================================================================== 7. P2 hardening


class TestL4RegexAndPathHardening:
    @pytest.mark.parametrize(
        "cmd",
        [
            "# python scripts/org_bus.py launch-one --level L4",
            "Set-Content notes.txt 'org_bus.py launch-one --level L4'",
            "pytest tests -k 'org_bus.py launch-one --level L4'",
            "python -m pytest -q tests -k 'fractalpus bus launch-one --level L4'",
            "rg 'org_bus.py launch-one --level L4' scripts",
            "Select-String -Path a.md -Pattern 'fractalpus bus launch-one --level L4'",
            "Write-Host 'fractalpus bus launch-one --level L4'",
        ],
    )
    def test_false_positives_not_blocked(self, tmp_path: Path, cmd: str) -> None:
        assert guard._detect_forbidden_depth_launch(cmd) is None
        repo = _mk_repo(tmp_path)
        assert _call(repo, "L3", "run_command", {"CommandLine": cmd}) == {"decision": "allow"}

    def test_l3_launch_allowed_at_l2_hard_blocked_at_l3(self, tmp_path: Path) -> None:
        cmd = "fractalpus bus launch-one --level L3 --role builder"
        assert guard._detect_forbidden_depth_launch(cmd) is None
        repo = _mk_repo(tmp_path)
        assert _call(repo, "L2", "run_command", {"CommandLine": cmd}) == {"decision": "allow"}
        res_l3 = _call(repo, "L3", "run_command", {"CommandLine": cmd})
        assert res_l3["decision"] == "deny"
        assert "HARD BLOCK: L3 must not call bus" in res_l3["reason"]

    @pytest.mark.parametrize(
        "cmd",
        [
            "fractalpus bus launch-one --lev L4 --role builder",
            "fractalpus bus launch-one --lev=L5 --role builder",
            "python -m scripts.org_bus launch-one --level L4",
            "python -m fractalpus.cli bus launch-one --level L4",
            '$lvl="L4"; fractalpus bus launch-one --level $lvl --role builder',
            '$args=@("--level","L4"); fractalpus bus launch-one @args',
            "python scripts/org_bus.py launch-one --level L4",
        ],
    )
    def test_bypasses_closed(self, tmp_path: Path, cmd: str) -> None:
        assert guard._detect_forbidden_depth_launch(cmd) is not None, cmd
        repo = _mk_repo(tmp_path)
        for lvl in ("L2", "L3"):
            res = _call(repo, lvl, "run_command", {"CommandLine": cmd})
            assert res["decision"] == "deny" and "L4+" in res["reason"], (lvl, cmd)

    def test_extended_length_prefix_stripping(self, tmp_path: Path) -> None:
        assert guard._strip_extended_length_prefix("\\\\?\\C:\\repo\\a.py") == "C:/repo/a.py"
        assert guard._strip_extended_length_prefix("//?/C:/repo/a.py") == "C:/repo/a.py"
        assert guard._strip_extended_length_prefix("\\\\?\\UNC\\srv\\share\\a.py") == "//srv/share/a.py"
        assert guard._strip_extended_length_prefix("//?/UNC/srv/share/a.py") == "//srv/share/a.py"
        assert guard._strip_extended_length_prefix("src/a.py") == "src/a.py"
        repo = _mk_repo(tmp_path)
        globs = [".ops/**"]
        plain = str(repo / ".ops" / "plan.md")
        assert guard.is_allowed_coordinator_path(plain, globs, repo)
        assert guard.is_allowed_coordinator_path("\\\\?\\" + plain, globs, repo)
        assert guard.is_allowed_coordinator_path("//?/" + plain.replace("\\", "/"), globs, repo)
        assert not guard.is_allowed_coordinator_path("\\\\?\\" + str(repo / "src" / "a.py"), globs, repo)
        assert all("?" not in c for c in guard._candidate_paths("\\\\?\\" + plain, repo))

    def test_hooks_json_portable_and_valid(self) -> None:
        raw = HOOKS_JSON.read_text(encoding="utf-8-sig")
        assert "||" not in raw
        cfg = json.loads(raw)
        cmds: list[str] = []

        def _walk(node: Any) -> None:
            if isinstance(node, dict):
                if node.get("type") == "command" and isinstance(node.get("command"), str):
                    cmds.append(node["command"])
                for v in node.values():
                    _walk(v)
            elif isinstance(node, list):
                for v in node:
                    _walk(v)

        _walk(cfg)
        assert cmds
        for c in cmds:
            assert "||" not in c and "&&" not in c
            m = re.search(r"\./(hooks/[A-Za-z0-9_]+\.py)", c)
            assert m, c
            assert (REPO_ROOT / m.group(1)).is_file(), c


# =========================================================================== 8. Wave 6F smoke


class TestWave6FRegressionSmoke:
    @pytest.mark.parametrize(
        "parent_level,expected",
        [("l2", "worker"), ("l3", "worker"), ("l1", "L0"), ("l0", "L0")],
    )
    def test_invoke_subagent_leaf_inherits_worker(self, tmp_path: Path, parent_level: str, expected: str) -> None:
        repo = _mk_repo(tmp_path)
        art = tmp_path / "parent_art"
        parent_cid = f"parent-{parent_level}"
        pcp_engine.mint_shift_card(
            conversation_id=parent_cid,
            level=parent_level,
            role="builder",
            slot=f"slot_{parent_level}",
            parent_conversation_id="cid-root",
            workspace_root=repo,
            artifact_dir=art,
            custom_pins=[],
            strict_index=True,
        )
        payload = {
            "cwd": str(repo),
            "conversationId": f"child-of-{parent_level}",
            "parentConversationId": parent_cid,
            "artifactDirectoryPath": str(tmp_path / "child_art"),
        }
        assert guard.resolve_caller_level(payload, repo) == expected

    def test_unknown_child_without_parent_fails_closed(self, tmp_path: Path) -> None:
        repo = _mk_repo(tmp_path)
        payload = {"cwd": str(repo), "conversationId": "orphan", "artifactDirectoryPath": str(tmp_path / "o")}
        assert guard.resolve_caller_level(payload, repo) == "L0"

    @pytest.mark.parametrize("level", ["L0", "L1"])
    def test_apply_patch_missing_target_fails_closed(self, tmp_path: Path, level: str) -> None:
        repo = _mk_repo(tmp_path)
        for args in ({}, {"patch": ""}, {"patch": "*** Begin Patch\n*** End Patch"}):
            res = _call(repo, level, "apply_patch", args)
            assert res["decision"] == "deny", (level, args, res)
        res = _call(repo, level, "edit_file", {})
        assert res["decision"] == "deny"


# =========================================================================== 9. pcp_recovery_hook (#113)


def _isolate_tempdir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    isolated = tmp_path / "_tmp"
    isolated.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(isolated))
    return isolated


def _setup_linked_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """Create a primary repo root and a linked worktree layout under tmp_path."""
    primary = tmp_path / "primary_repo"
    wt_gitdir = primary / ".git" / "worktrees" / "wt1"
    wt_gitdir.mkdir(parents=True, exist_ok=True)
    (wt_gitdir / "commondir").write_text("../..\n", encoding="utf-8")

    linked_wt = tmp_path / "linked_wt1"
    linked_wt.mkdir(parents=True, exist_ok=True)
    (linked_wt / ".git").write_text(f"gitdir: {wt_gitdir}\n", encoding="utf-8")
    return primary, linked_wt


def _write_jsonl(path: Path, records: list[dict[str, Any]], *, append: bool = False) -> None:
    mode = "a" if append else "w"
    with path.open(mode, encoding="utf-8", newline="\n") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")


def _read_sidecar(done_sentinel: Path, conv_id: str) -> dict[str, Any]:
    sidecar = done_sentinel.parent / f"manifest_telemetry_{hook._safe_cid(conv_id)}.json"
    return json.loads(sidecar.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 9.1. Deterministic compaction sidecar flush & linked worktree persistence
# ---------------------------------------------------------------------------

def test_compaction_sidecar_flush_linked_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_tempdir(monkeypatch, tmp_path)
    primary, linked_wt = _setup_linked_worktree(tmp_path)
    resolved = pcp_engine.resolve_primary_repo_root(linked_wt)
    assert resolved is not None and pcp_engine.paths_equal(resolved, primary)

    ops_dir = tmp_path / "ops_shift"
    ops_dir.mkdir(parents=True, exist_ok=True)
    done_sentinel = ops_dir / "DONE.json"
    sidecar_path = ops_dir / f"manifest_telemetry_{hook._safe_cid('conv-wt-flush')}.json"
    art_dir = tmp_path / "art"
    transcript = tmp_path / "transcript.jsonl"
    cid = "conv-wt-flush"

    pcp_engine.mint_shift_card(
        conversation_id=cid,
        level="L2",
        role="builder",
        slot="l2_wt_flush",
        parent_conversation_id="conv-l1",
        workspace_root=primary,
        done_sentinel=str(done_sentinel),
        custom_pins=["Flush sidecar on every checkpoint"],
        strict_index=True,
    )

    payload = {
        "conversationId": cid,
        "transcriptPath": str(transcript),
        "artifactDirectoryPath": str(art_dir),
        "cwd": str(linked_wt),
        "invocationNum": 1,
        "initialNumSteps": 10,
    }

    # CP #1
    _write_jsonl(
        transcript,
        [{"step_index": 10, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "cp1"}],
    )
    r1 = hook.handle_pre_invocation(payload)
    assert len(r1.get("injectSteps", [])) == 1
    assert sidecar_path.is_file()
    sc1 = _read_sidecar(done_sentinel, cid)
    assert sc1["conversations"][0]["compactions"] == 1

    # Simulate stale telemetry_emitted_sig matching the upcoming CP #2 snapshot AND delete sidecar
    # to prove a new checkpoint transition still deterministically flushes the sidecar.
    state_paths = hook._primary_and_fallback_state_files(payload)
    st = hook._load_state(state_paths, cid, str(transcript))
    predicted = dict(st)
    predicted["compactions"] = 2
    predicted["steps"] = 25
    pred_sig = json.dumps(
        hook.build_telemetry_snapshot(predicted, cid), sort_keys=True, separators=(",", ":")
    )
    st["telemetry_emitted_sig"] = pred_sig
    hook._save_state(state_paths, st)
    sidecar_path.unlink()

    # CP #2
    _write_jsonl(
        transcript,
        [{"step_index": 25, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "cp2"}],
        append=True,
    )
    r2 = hook.handle_pre_invocation(dict(payload, invocationNum=2, initialNumSteps=25))
    assert len(r2.get("injectSteps", [])) == 1
    assert sidecar_path.is_file(), "CP #2 must deterministically flush manifest_telemetry_<cid>.json"
    sc2 = _read_sidecar(done_sentinel, cid)
    assert sc2["conversations"][0]["compactions"] == 2


# ---------------------------------------------------------------------------
# 9.2. Astra P1-B2 — Fresher fallback state beats stale primary
# ---------------------------------------------------------------------------

def test_fresher_fallback_state_beats_stale_primary(tmp_path: Path) -> None:
    cid = "conv-p1-b2"
    transcript_path = str(tmp_path / "transcript.jsonl")
    primary = tmp_path / "primary" / ".pcp_state.json"
    fallback = tmp_path / "fallback" / ".pcp_state.json"

    stale_primary = hook._default_state(cid, transcript_path)
    stale_primary.update(
        {
            "last_offset": 100,
            "checkpoint_count": 0,
            "checkpoint_ids": [],
            "injected_checkpoint_ids": [],
            "steps": 2,
            "fingerprint": "stale",
        }
    )
    fresher_fallback = hook._default_state(cid, transcript_path)
    fresher_fallback.update(
        {
            "last_offset": 500,
            "checkpoint_count": 1,
            "checkpoint_ids": ["step:10"],
            "injected_checkpoint_ids": ["step:10"],
            "steps": 12,
            "fingerprint": "fresh",
        }
    )
    hook._atomic_write_json(primary, stale_primary)
    hook._atomic_write_json(fallback, fresher_fallback)

    loaded = hook._load_state([primary, fallback], cid, transcript_path)
    assert loaded["last_offset"] == 500
    assert loaded["steps"] == 12
    assert loaded["checkpoint_ids"] == ["step:10"]
    assert loaded["injected_checkpoint_ids"] == ["step:10"]


def test_state_load_tie_break_prefers_primary(tmp_path: Path) -> None:
    cid = "conv-p1-b2-tie"
    transcript_path = str(tmp_path / "transcript.jsonl")
    primary = tmp_path / "primary.json"
    fallback = tmp_path / "fallback.json"

    base = hook._default_state(cid, transcript_path)
    base.update(
        {
            "last_offset": 250,
            "checkpoint_count": 1,
            "checkpoint_ids": ["step:5"],
            "injected_checkpoint_ids": ["step:5"],
            "steps": 7,
        }
    )
    prim_data = dict(base, fingerprint="from-primary")
    fb_data = dict(base, fingerprint="from-fallback")
    hook._atomic_write_json(primary, prim_data)
    hook._atomic_write_json(fallback, fb_data)

    loaded = hook._load_state([primary, fallback], cid, transcript_path)
    assert loaded["fingerprint"] == "from-primary"


def test_state_load_ignores_corrupt_fallback(tmp_path: Path) -> None:
    cid = "conv-p1-b2-corrupt"
    transcript_path = str(tmp_path / "transcript.jsonl")
    primary = tmp_path / "primary.json"
    fallback = tmp_path / "fallback.json"

    prim_data = hook._default_state(cid, transcript_path)
    prim_data.update({"last_offset": 120, "steps": 4, "checkpoint_count": 0})
    hook._atomic_write_json(primary, prim_data)
    fallback.write_text("{not valid json!!!", encoding="utf-8")

    loaded = hook._load_state([primary, fallback], cid, transcript_path)
    assert loaded["last_offset"] == 120
    assert loaded["steps"] == 4


# ---------------------------------------------------------------------------
# 9.3. Astra P1-B4 — Windows path normalization
# ---------------------------------------------------------------------------

def test_windows_path_normalization_preserves_state_and_prevents_double_inject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_tempdir(monkeypatch, tmp_path)
    cid = "conv-p1-b4"
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    art_dir = tmp_path / "art"
    sub = tmp_path / "bar"
    sub.mkdir(parents=True, exist_ok=True)
    transcript = sub / "transcript.jsonl"
    _write_jsonl(
        transcript,
        [{"step_index": 30, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "cp30"}],
    )

    pcp_engine.mint_shift_card(
        conversation_id=cid,
        level="L2",
        role="builder",
        slot="l2_p1_b4",
        parent_conversation_id="conv-l1",
        workspace_root=repo,
        custom_pins=["Normalize Windows paths"],
        strict_index=True,
    )

    # Build forward-slash lowercase-drive variant with redundant "foo/.." segment.
    fwd = transcript.resolve().as_posix()
    if len(fwd) >= 2 and fwd[1] == ":":
        fwd_variant = fwd[0].lower() + fwd[1:]
    else:
        fwd_variant = fwd
    parent_fwd, name = fwd_variant.rsplit("/", 1)
    (transcript.parent / "foo").mkdir(parents=True, exist_ok=True)
    saved_path_str = f"{parent_fwd}/foo/../{name}"

    # Build backslash uppercase-drive variant with redundant ".\".
    win_variant = str(transcript.resolve())
    if len(win_variant) >= 2 and win_variant[1] == ":":
        win_variant = win_variant[0].upper() + win_variant[1:]
    parent_win, win_name = win_variant.rsplit("\\", 1) if "\\" in win_variant else win_variant.rsplit("/", 1)
    sep = "\\" if "\\" in win_variant else "/"
    lookup_path_str = f"{parent_win}{sep}.{sep}{win_name}"

    save_payload = {
        "conversationId": cid,
        "transcriptPath": saved_path_str,
        "artifactDirectoryPath": str(art_dir),
        "cwd": str(repo),
        "invocationNum": 0,
        "initialNumSteps": 30,
    }
    first_res = hook.handle_pre_invocation(save_payload)
    assert len(first_res.get("injectSteps", [])) == 1

    state_paths = hook._primary_and_fallback_state_files(save_payload)
    loaded = hook._load_state(state_paths, cid, lookup_path_str)
    assert loaded["last_offset"] > 0
    assert "step:30" in loaded["injected_checkpoint_ids"]

    lookup_payload = dict(save_payload, transcriptPath=lookup_path_str, invocationNum=1)
    second_res = hook.handle_pre_invocation(lookup_payload)
    assert second_res == {}, f"Expected debounce, got double-inject: {second_res}"


# ---------------------------------------------------------------------------
# 9.4. Astra P1-B5 — Preserve [SHIFT_ROTATION_TRIGGER] under tight budgets
# ---------------------------------------------------------------------------

def test_append_compaction_trail_preserves_rotation_trigger_tight_budget() -> None:
    base_text = (
        "Header context\n\n"
        "## [SHIFT_ROTATION_TRIGGER]\n"
        "Excellent work. Your shift is over. The mission continues."
    )
    trail = "## Anchored Compaction Trail\n" + ("- item " * 120)
    assert len(trail) > 750

    res = hook._append_compaction_trail(base_text, trail, max_chars=512)
    assert len(res) <= 512
    assert "[SHIFT_ROTATION_TRIGGER]" in res


def test_append_compaction_trail_preserves_bare_rotation_trigger_and_tiny_budget() -> None:
    base_text = "Header context\n\n[SHIFT_ROTATION_TRIGGER]\nRotate immediately."
    trail = "## Anchored Compaction Trail\n" + ("- item " * 120)
    assert len(trail) > 750

    res_512 = hook._append_compaction_trail(base_text, trail, max_chars=512)
    assert len(res_512) <= 512
    assert "[SHIFT_ROTATION_TRIGGER]" in res_512

    res_40 = hook._append_compaction_trail(base_text, trail, max_chars=40)
    assert len(res_40) <= 40
    assert "[SHIFT_ROTATION_TRIGGER]" in res_40


# ---------------------------------------------------------------------------
# 9.5. Astra P1-B6 — Cross-process RMW serialization
# ---------------------------------------------------------------------------

def test_cross_process_rmw_serialization_no_double_inject(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    art_dir = tmp_path / "art"
    iso_tmp = tmp_path / "_tmp"
    iso_tmp.mkdir(parents=True, exist_ok=True)
    transcript = tmp_path / "transcript.jsonl"
    cid = "conv-p1-b6-race"

    pcp_engine.mint_shift_card(
        conversation_id=cid,
        level="L2",
        role="builder",
        slot="l2_race",
        parent_conversation_id="conv-l1",
        workspace_root=repo,
        custom_pins=["Exactly-once checkpoint injection"],
        strict_index=True,
    )
    _write_jsonl(
        transcript,
        [{"step_index": 42, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "race-cp"}],
    )

    payload_bytes = json.dumps(
        {
            "conversationId": cid,
            "transcriptPath": str(transcript),
            "artifactDirectoryPath": str(art_dir),
            "cwd": str(repo),
            "invocationNum": 0,
            "initialNumSteps": 42,
        }
    ).encode("utf-8")

    hook_script = str(HOOKS_DIR / "pcp_recovery_hook.py")
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)
    env["TMP"] = str(iso_tmp)
    env["TEMP"] = str(iso_tmp)

    procs = [
        subprocess.Popen(
            [sys.executable, hook_script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        for _ in range(4)
    ]

    results: list[dict[str, Any]] = []
    for proc in procs:
        out, err = proc.communicate(input=payload_bytes, timeout=20)
        assert proc.returncode == 0, f"Hook subprocess failed ({proc.returncode}): {err.decode('utf-8', 'replace')}"
        parsed = json.loads(out.decode("utf-8"))
        assert isinstance(parsed, dict)
        results.append(parsed)

    injected = [r for r in results if len(r.get("injectSteps", [])) > 0]
    debounced = [r for r in results if r == {}]
    assert len(injected) == 1, f"Expected exactly 1 injection across 4 processes, got {len(injected)}: {results}"
    assert len(debounced) == len(procs) - len(injected), f"Expected {len(procs) - len(injected)} debounced responses, got {len(debounced)}: {results}"


# ---------------------------------------------------------------------------
# 9.6. Astra P2 — Recovery hook edge cases
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_value", ["abc", -5, True, 10**25])
def test_load_state_sanitizes_corrupt_numeric_fields(tmp_path: Path, bad_value: Any) -> None:
    cid = "conv-p2-nums"
    transcript_path = str(tmp_path / "transcript.jsonl")
    state_file = tmp_path / "state.json"

    data = hook._default_state(cid, transcript_path)
    for field in (
        "last_offset",
        "steps",
        "ops_steps",
        "strategy_steps",
        "compactions",
        "checkpoint_count",
        "ci_commands_seen",
        "ci_failed_count",
    ):
        data[field] = bad_value
    state_file.write_text(json.dumps(data), encoding="utf-8")

    loaded = hook._load_state([state_file], cid, transcript_path)
    assert loaded["last_offset"] == 0
    for field in (
        "steps",
        "ops_steps",
        "strategy_steps",
        "compactions",
        "checkpoint_count",
        "ci_commands_seen",
        "ci_failed_count",
    ):
        val = loaded[field]
        assert isinstance(val, int) and not isinstance(val, bool)
        assert val >= 0


def test_load_state_corrupt_json_fails_safe(tmp_path: Path) -> None:
    cid = "conv-p2-badjson"
    transcript_path = str(tmp_path / "transcript.jsonl")
    state_file = tmp_path / "state.json"
    state_file.write_text("{corrupt", encoding="utf-8")

    loaded = hook._load_state([state_file], cid, transcript_path)
    assert loaded["last_offset"] == 0
    assert loaded["steps"] == 0
    assert loaded["checkpoint_ids"] == []


def test_scan_telemetry_delta_transient_oserror_does_not_advance_offset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_tempdir(monkeypatch, tmp_path)
    cid = "conv-p2-oserror"
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    art_dir = tmp_path / "art"
    transcript = tmp_path / "transcript.jsonl"

    _write_jsonl(
        transcript,
        [
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {"name": "write_file", "args": {"Path": "src/recovered.py"}},
                    {"name": "run_command", "args": {"CommandLine": "pytest tests/test_recovered.py"}},
                ],
            },
            {"step_index": 2, "source": "MODEL", "type": "GENERIC", "exit_code": 3},
        ],
    )

    # Direct helper check: _scan_telemetry_delta returns False on OSError
    orig_open = Path.open
    fail_direct = True

    def _flaky_direct_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        nonlocal fail_direct
        if fail_direct and self == transcript:
            fail_direct = False
            raise OSError("transient read error")
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _flaky_direct_open)
    direct_state = hook._default_state(cid, str(transcript))
    direct_ok = hook._scan_telemetry_delta(transcript, 0, transcript.stat().st_size, direct_state)
    assert direct_ok is False

    # End-to-end handle_pre_invocation check: transient OSError inside _scan_telemetry_delta
    # must NOT advance last_offset past delta_start; retry recovers steps/touched_files/failures.
    should_fail = True

    def _flaky_hook_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        nonlocal should_fail
        if should_fail and self == transcript and sys._getframe(1).f_code.co_name == "_scan_telemetry_delta":
            should_fail = False
            raise OSError("transient delta read error")
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _flaky_hook_open)
    payload = {
        "conversationId": cid,
        "transcriptPath": str(transcript),
        "artifactDirectoryPath": str(art_dir),
        "cwd": str(repo),
        "invocationNum": 0,
        "initialNumSteps": 0,
    }
    assert hook.handle_pre_invocation(payload) == {}
    state_paths = hook._primary_and_fallback_state_files(payload)
    st_after_err = hook._load_state(state_paths, cid, str(transcript))
    assert st_after_err["last_offset"] == 0, "last_offset must not advance when _scan_telemetry_delta fails"
    assert st_after_err["touched_files"] == []
    assert st_after_err["recent_failures"] == []

    # Second call succeeds without OSError and scans the previously unread bytes.
    assert hook.handle_pre_invocation(dict(payload, invocationNum=1)) == {}
    st_recovered = hook._load_state(state_paths, cid, str(transcript))
    assert st_recovered["last_offset"] == transcript.stat().st_size
    assert st_recovered["steps"] >= 2
    assert "src/recovered.py" in st_recovered["touched_files"]
    assert len(st_recovered["recent_failures"]) == 1
    assert st_recovered["recent_failures"][0]["exit_code"] == 3
    assert "pytest tests/test_recovered.py" in st_recovered["recent_failures"][0]["cmd"]


def test_fifo_64_overflow_alignment_and_trailing_failure(tmp_path: Path) -> None:
    transcript = tmp_path / "fifo.jsonl"
    tool_calls = [
        {"name": "run_command", "args": {"CommandLine": f"echo cmd_{i:02d}"}}
        for i in range(71)
    ]
    tool_calls.append({"name": "run_command", "args": {"CommandLine": "pytest tests/final_72.py"}})

    records: list[dict[str, Any]] = [
        {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "tool_calls": tool_calls}
    ]
    for i in range(71):
        records.append({"step_index": i + 2, "source": "MODEL", "type": "GENERIC", "exit_code": 0})
    records.append({"step_index": 73, "source": "MODEL", "type": "GENERIC", "exit_code": 2})
    _write_jsonl(transcript, records)

    # First scan only the tool_calls line to inspect capped pending queues before exit codes drain them.
    first_line_len = len(transcript.read_bytes().splitlines(keepends=True)[0])
    state_mid = hook._default_state("conv-fifo", str(transcript))
    hook._scan_telemetry_delta(transcript, 0, first_line_len, state_mid)
    assert len(state_mid["pending_ci_checks"]) <= 64
    assert len(state_mid["pending_commands"]) <= 64
    assert len(state_mid["pending_ci_checks"]) == len(state_mid["pending_commands"])
    assert state_mid["pending_commands"][-1] == "pytest tests/final_72.py"
    assert state_mid["pending_ci_checks"][-1] is True

    # Direct _align_pending_queues check when both lists exceed 64.
    long_ci = [i % 2 == 0 for i in range(75)]
    long_cmds = [f"cmd_{i}" for i in range(75)]
    aligned_ci, aligned_cmds = hook._align_pending_queues(long_ci, long_cmds)
    assert len(aligned_ci) <= 64
    assert len(aligned_ci) == len(aligned_cmds)
    assert aligned_cmds[0] == "cmd_11"
    assert aligned_cmds[-1] == "cmd_74"

    # Full scan: bounded FIFO of 64 retains cmd_08..cmd_70 + pytest tests/final_72.py.
    # Drain those 64 retained entries with 63 zero exits + trailing exit_code=2 on the 64th.
    drain_records: list[dict[str, Any]] = [
        {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "tool_calls": tool_calls}
    ]
    for i in range(63):
        drain_records.append({"step_index": i + 2, "source": "MODEL", "type": "GENERIC", "exit_code": 0})
    drain_records.append({"step_index": 65, "source": "MODEL", "type": "GENERIC", "exit_code": 2})
    _write_jsonl(transcript, drain_records)
    state_full = hook._default_state("conv-fifo", str(transcript))
    hook._scan_telemetry_delta(transcript, 0, transcript.stat().st_size, state_full)
    assert len(state_full["pending_ci_checks"]) <= 64
    assert len(state_full["pending_commands"]) <= 64
    assert state_full["recent_failures"] == [{"cmd": "pytest tests/final_72.py", "exit_code": 2}]


def test_duplicate_checkpoint_banner_step_lines_inject_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_tempdir(monkeypatch, tmp_path)
    cid = "conv-p2-dupcp"
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    art_dir = tmp_path / "art"
    transcript = tmp_path / "transcript.jsonl"

    pcp_engine.mint_shift_card(
        conversation_id=cid,
        level="L2",
        role="builder",
        slot="l2_dupcp",
        parent_conversation_id="conv-l1",
        workspace_root=repo,
        custom_pins=["Deduplicate checkpoint steps"],
        strict_index=True,
    )
    _write_jsonl(
        transcript,
        [
            {"step_index": 50, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "dup-1"},
            {"step_index": 50, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "dup-2"},
        ],
    )
    payload = {
        "conversationId": cid,
        "transcriptPath": str(transcript),
        "artifactDirectoryPath": str(art_dir),
        "cwd": str(repo),
        "invocationNum": 0,
        "initialNumSteps": 50,
    }
    r1 = hook.handle_pre_invocation(payload)
    assert len(r1.get("injectSteps", [])) == 1

    r2 = hook.handle_pre_invocation(dict(payload, invocationNum=1))
    assert r2 == {}

    state_paths = hook._primary_and_fallback_state_files(payload)
    st = hook._load_state(state_paths, cid, str(transcript))
    assert len(st["checkpoint_ids"]) == len(set(st["checkpoint_ids"]))
    assert len(st["injected_checkpoint_ids"]) == len(set(st["injected_checkpoint_ids"]))
    assert st["checkpoint_ids"] == ["step:50"]
    assert st["injected_checkpoint_ids"] == ["step:50"]


def test_missing_shift_card_does_not_mark_telemetry_emitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_tempdir(monkeypatch, tmp_path)
    cid = "conv-p2-noscard"
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    ops_dir = tmp_path / "ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    done_sentinel = ops_dir / "DONE.json"
    sidecar_path = ops_dir / f"manifest_telemetry_{hook._safe_cid(cid)}.json"
    art_dir = tmp_path / "art"
    transcript = tmp_path / "transcript.jsonl"

    _write_jsonl(
        transcript,
        [{"step_index": 12, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "cp12"}],
    )
    payload = {
        "conversationId": cid,
        "transcriptPath": str(transcript),
        "artifactDirectoryPath": str(art_dir),
        "cwd": str(repo),
        "invocationNum": 0,
        "initialNumSteps": 12,
    }

    # No shift card minted yet -> interactive_default with empty done_sentinel.
    r1 = hook.handle_pre_invocation(payload)
    assert len(r1.get("injectSteps", [])) == 1
    assert not sidecar_path.exists()
    state_paths = hook._primary_and_fallback_state_files(payload)
    st_before = hook._load_state(state_paths, cid, str(transcript))
    assert st_before["telemetry_emitted_sig"] == ""

    # Now mint a shift card with done_sentinel and re-run -> sidecar IS written and sig IS set.
    pcp_engine.mint_shift_card(
        conversation_id=cid,
        level="L2",
        role="builder",
        slot="l2_minted_later",
        parent_conversation_id="conv-l1",
        workspace_root=repo,
        done_sentinel=str(done_sentinel),
        custom_pins=["Emit telemetry once card exists"],
        strict_index=True,
    )
    hook.handle_pre_invocation(dict(payload, invocationNum=1))
    assert sidecar_path.is_file()
    sc = _read_sidecar(done_sentinel, cid)
    assert sc["conversations"][0]["compactions"] == 1
    st_after = hook._load_state(state_paths, cid, str(transcript))
    assert st_after["telemetry_emitted_sig"] != ""
