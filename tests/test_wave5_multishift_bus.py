"""End-to-end tests for Wave 5 Epic #67 & Human v1.2.0 deliverables.

Exercises real CLI/hook subprocess stdin/stdout execution alongside focused
direct-API tests for network/RPC boundaries (`call_cs`, `gh`, `os.replace`).

Covers:
  1. #68 `org_bus.py rebind`
  2. #69(a) Merge-train-aware `[PORTFOLIO PULSE]` + Human v1.2.0 Impulse-Gate
  3. #69(b) Offline cached SemVer update banner (`hooks/session_start.py`)
  4. #70 `rsi_metrics.py` per-role scorecards & banned-model-safe `role_overrides`
  5. #70 Typed schema-validated blackboard (`board-post` / `board-read`)
  6. Human v1.2.0 `DONE.json` honesty ladder & Brooks's Law topology check
  7. Human v1.2.0 `gh_board.py apply-plan` label pre-flight & legacy compat
"""
from __future__ import annotations

import ast
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from typing import Any
from unittest import mock

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
_HOOKS_DIR = _REPO_ROOT / "hooks"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import gh_board  # noqa: E402
import org_bus  # noqa: E402
import rsi_metrics  # noqa: E402

_ORG_BUS_PY = _SCRIPTS_DIR / "org_bus.py"
_RSI_METRICS_PY = _SCRIPTS_DIR / "rsi_metrics.py"
_GH_BOARD_PY = _SCRIPTS_DIR / "gh_board.py"
_TOPOLOGY_HOOK_PY = _HOOKS_DIR / "fractal_topology_guard.py"
_SESSION_START_PY = _HOOKS_DIR / "session_start.py"


def _write_json(path: pathlib.Path, data: Any, *, bom: bool = False) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2)
    if bom:
        text = "\ufeff" + text
    path.write_text(text, encoding="utf-8")
    return path


_ISOLATED_ENV_KEYS = (
    "FRACTALPUS_USER_CONFIG",
    "FRACTALPUS_CONFIG",
    "FRACTALPUS_BANNED_MODELS",
    "FRACTALPUS_BANNED_MODELS_MODE",
    "FRACTALPUS_UNBAN_MODELS",
)


def _isolated_policy_env(
    root: pathlib.Path,
    *,
    home_dir: pathlib.Path | None = None,
    user_config: pathlib.Path | None = None,
    project_config: pathlib.Path | None = None,
) -> dict[str, str]:
    eff_home = home_dir if home_dir is not None else (root / "home")
    eff_home.mkdir(parents=True, exist_ok=True)
    eff_user_cfg = user_config if user_config is not None else _write_json(eff_home / ".fractalpus" / "isolated_user_config.json", {})
    env = {
        "HOME": str(eff_home),
        "USERPROFILE": str(eff_home),
        "XDG_CONFIG_HOME": str(eff_home / ".config"),
        "FRACTALPUS_USER_CONFIG": str(eff_user_cfg),
        "FRACTALPUS_CONFIG": str(project_config) if project_config is not None else "",
        "FRACTALPUS_BANNED_MODELS": "",
        "FRACTALPUS_BANNED_MODELS_MODE": "",
        "FRACTALPUS_UNBAN_MODELS": "",
    }
    return env


def _run_py(
    script: pathlib.Path,
    args: list[str] | None = None,
    *,
    stdin_text: str | None = None,
    cwd: pathlib.Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, "-B", str(script), *(args or [])]
    eff_env = os.environ.copy()
    for key in _ISOLATED_ENV_KEYS:
        eff_env.pop(key, None)
    eff_env["PYTHONDONTWRITEBYTECODE"] = "1"
    eff_env["PYTHONIOENCODING"] = "utf-8"
    if env:
        eff_env.update(env)
    return subprocess.run(
        cmd,
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(cwd) if cwd is not None else str(_REPO_ROOT),
        env=eff_env,
        timeout=30,
        check=False,
    )


def _run_hook(
    hook_path: pathlib.Path,
    payload: dict[str, Any],
    *,
    cwd: pathlib.Path | None = None,
    env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    proc = _run_py(hook_path, stdin_text=json.dumps(payload), cwd=cwd, env=env)
    parsed = json.loads(proc.stdout) if proc.stdout.strip() else {}
    return proc, parsed


def _init_git_repo(repo_dir: pathlib.Path, commit_messages: list[str]) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    git_env = os.environ.copy()
    git_env["GIT_AUTHOR_NAME"] = "Test Bot"
    git_env["GIT_AUTHOR_EMAIL"] = "bot@example.invalid"
    git_env["GIT_COMMITTER_NAME"] = "Test Bot"
    git_env["GIT_COMMITTER_EMAIL"] = "bot@example.invalid"

    def _git(*args: str) -> None:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=git_env,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")

    _git("init", "-q")
    _git("config", "user.name", "Test Bot")
    _git("config", "user.email", "bot@example.invalid")
    tracker = repo_dir / "history.log"
    for idx, msg in enumerate(commit_messages):
        tracker.write_text(f"{idx}:{msg}\n", encoding="utf-8")
        _git("add", "history.log")
        _git("commit", "-q", "-m", msg)


try:
    from scripts._sibling_loader import load_sibling_module
except ModuleNotFoundError:
    import importlib.util as _importlib_util

    _helper_path = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "_sibling_loader.py"
    _spec = _importlib_util.spec_from_file_location("_sibling_loader_fallback", _helper_path)
    assert _spec is not None and _spec.loader is not None
    _mod = _importlib_util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    load_sibling_module = _mod.load_sibling_module


def _load_module_from_path(name: str, path: pathlib.Path):
    return load_sibling_module(
        path.stem,
        base_dir=path.parent,
        cache_name=name,
    )


class TestOrgBusRebind(unittest.TestCase):
    """#68: `org_bus.py rebind` real CLI + mocked `call_cs` + Windows retry."""

    def _build_fixture(self, root: pathlib.Path) -> dict[str, pathlib.Path]:
        shifts_dir = root / "shifts"
        shifts_dir.mkdir(parents=True, exist_ok=True)
        out_a = root / "slot_a"
        out_b = root / "slot_b"
        out_done = root / "slot_done"
        out_ret = root / "slot_ret"
        for d in (out_a, out_b, out_done, out_ret):
            d.mkdir(parents=True, exist_ok=True)

        # Card A is referenced by output_dir/pcp_card.json, pcp_card_path, AND pcp_card_indices
        # to verify path deduplication updates it exactly once.
        card_a = _write_json(
            out_a / "pcp_card.json",
            {
                "conversation_id": "cid-a",
                "slot": "slot_a",
                "parent_conversation_id": "cid-old",
                "status": "active",
            },
        )
        card_a_idx = _write_json(
            shifts_dir / "cid-a.json",
            {
                "conversation_id": "cid-a",
                "slot": "slot_a",
                "parent_conversation_id": "cid-old",
                "status": "active",
            },
        )
        card_b = _write_json(
            shifts_dir / "cid-b.json",
            {
                "conversation_id": "cid-b",
                "slot": "slot_b",
                "parent_conversation_id": "cid-old",
                "status": "active",
            },
        )
        deliv_done = out_done / "deliverable.md"
        deliv_done.write_text("# Done\n", encoding="utf-8")
        done_sentinel = _write_json(
            out_done / "DONE.json",
            {
                "slot": "slot_done",
                "status": "completed",
                "conversation_id": "cid-done",
                "deliverable_path": str(deliv_done),
                "completed_utc": "2026-12-19T00:00:00Z",
            },
        )
        card_ret = _write_json(
            shifts_dir / "cid-ret.json",
            {
                "conversation_id": "cid-ret",
                "slot": "slot_ret",
                "parent_conversation_id": "cid-old",
                "status": "retired",
                "retired_utc": "2026-12-19T00:01:00Z",
            },
        )
        manifest = _write_json(
            root / "manifest.json",
            {
                "parent_conversation_id": "cid-old",
                "shifts_dir": str(shifts_dir),
                "conversations": [
                    {
                        "slot": "slot_a",
                        "conversation_id": "cid-a",
                        "status": "active",
                        "parent_conversation_id": "cid-old",
                        "output_dir": str(out_a),
                        "pcp_card_path": str(card_a),
                        "pcp_card_indices": [str(card_a), str(card_a_idx)],
                    },
                    {
                        "slot": "slot_b",
                        "conversation_id": "cid-b",
                        "status": "active",
                        "parent_conversation_id": "cid-old",
                        "output_dir": str(out_b),
                    },
                    {
                        "slot": "slot_done",
                        "conversation_id": "cid-done",
                        "status": "active",
                        "parent_conversation_id": "cid-old",
                        "done_sentinel": str(done_sentinel),
                        "output_dir": str(out_done),
                    },
                    {
                        "slot": "slot_ret",
                        "conversation_id": "cid-ret",
                        "status": "active",
                        "parent_conversation_id": "cid-old",
                        "output_dir": str(out_ret),
                    },
                    {
                        "slot": "slot_unlaunched",
                        "conversation_id": "",
                        "status": "pending",
                    },
                ],
            },
        )
        return {
            "manifest": manifest,
            "shifts_dir": shifts_dir,
            "card_a": card_a,
            "card_a_idx": card_a_idx,
            "card_b": card_b,
            "card_ret": card_ret,
        }

    def test_rebind_cli_dry_run_scoped_idempotent_and_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fx = self._build_fixture(pathlib.Path(td))
            mp = str(fx["manifest"])

            # 1. Invalid args -> exit 2
            p_bad_parent = _run_py(_ORG_BUS_PY, ["rebind", "--manifest", mp, "--parent-cid", "   "])
            self.assertEqual(p_bad_parent.returncode, 2, p_bad_parent.stderr)
            p_miss = _run_py(
                _ORG_BUS_PY,
                ["rebind", "--manifest", str(pathlib.Path(td) / "nope.json"), "--parent-cid", "cid-new"],
            )
            self.assertEqual(p_miss.returncode, 2, p_miss.stderr)
            p_bad_slot = _run_py(
                _ORG_BUS_PY,
                ["rebind", "--manifest", mp, "--parent-cid", "cid-new", "--slot", "missing_slot"],
            )
            self.assertEqual(p_bad_slot.returncode, 2, p_bad_slot.stderr)

            # 2. --dry-run mutates nothing and lists would_notify + skipped reasons
            p_dry = _run_py(
                _ORG_BUS_PY,
                ["rebind", "--manifest", mp, "--parent-cid", "cid-new", "--dry-run", "--json"],
            )
            self.assertEqual(p_dry.returncode, 0, p_dry.stderr)
            dry_data = json.loads(p_dry.stdout)
            self.assertTrue(dry_data["dry_run"])
            self.assertEqual(dry_data["would_notify"], ["cid-a", "cid-b"])
            skip_map = {s["slot"]: s["reason"] for s in dry_data["skipped"]}
            self.assertEqual(skip_map["slot_done"], "done_sentinel")
            self.assertEqual(skip_map["slot_ret"], "card_retired")
            self.assertEqual(skip_map["slot_unlaunched"], "unlaunched")
            # Confirm disk untouched
            self.assertEqual(
                json.loads(fx["manifest"].read_text(encoding="utf-8"))["parent_conversation_id"],
                "cid-old",
            )
            # Confirm deduped card paths for slot_a
            slot_a_dry = next(r for r in dry_data["rebound"] if r["slot"] == "slot_a")
            self.assertEqual(len(slot_a_dry["cards_updated"]), 2)
            self.assertEqual(len(set(slot_a_dry["cards_updated"])), 2)

            # 3. Scoped --slot --no-notify updates ONLY slot_a and preserves manifest root parent
            p_scoped = _run_py(
                _ORG_BUS_PY,
                [
                    "rebind",
                    "--manifest",
                    mp,
                    "--parent-cid",
                    "cid-new",
                    "--slot",
                    "slot_a",
                    "--no-notify",
                ],
            )
            self.assertEqual(p_scoped.returncode, 0, p_scoped.stderr)
            sc_data = json.loads(p_scoped.stdout)
            self.assertEqual([r["slot"] for r in sc_data["rebound"]], ["slot_a"])
            self.assertEqual(
                json.loads(fx["manifest"].read_text(encoding="utf-8"))["parent_conversation_id"],
                "cid-old",
            )
            self.assertEqual(
                json.loads(fx["card_a"].read_text(encoding="utf-8"))["parent_conversation_id"],
                "cid-new",
            )
            self.assertEqual(
                json.loads(fx["card_b"].read_text(encoding="utf-8"))["parent_conversation_id"],
                "cid-old",
            )

            # 4. Full --no-notify rebinds slot_b + manifest root, marks slot_a unchanged
            p_full = _run_py(
                _ORG_BUS_PY,
                ["rebind", "--manifest", mp, "--parent-cid", "cid-new", "--no-notify"],
            )
            self.assertEqual(p_full.returncode, 0, p_full.stderr)
            full_data = json.loads(p_full.stdout)
            self.assertEqual([r["slot"] for r in full_data["rebound"]], ["slot_b"])
            self.assertEqual([u["slot"] for u in full_data["unchanged"]], ["slot_a"])
            self.assertEqual(
                json.loads(fx["manifest"].read_text(encoding="utf-8"))["parent_conversation_id"],
                "cid-new",
            )

            # 5. Idempotent repeat -> empty rebound, both active slots unchanged
            p_idem = _run_py(
                _ORG_BUS_PY,
                ["rebind", "--manifest", mp, "--parent-cid", "cid-new", "--no-notify"],
            )
            self.assertEqual(p_idem.returncode, 0, p_idem.stderr)
            idem_data = json.loads(p_idem.stdout)
            self.assertEqual(idem_data["rebound"], [])
            self.assertEqual(
                sorted(u["slot"] for u in idem_data["unchanged"]),
                ["slot_a", "slot_b"],
            )

    def test_rebind_notify_partial_failure_and_permission_retry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fx = self._build_fixture(pathlib.Path(td))
            calls: list[tuple[str, dict[str, Any]]] = []

            def fake_call_cs(method: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
                calls.append((method, payload))
                if payload.get("conversationId") == "cid-b":
                    raise RuntimeError("transient RPC failure")
                return {"ok": True}

            real_replace = os.replace
            replace_attempts = {"n": 0}

            def flaky_replace(src: str, dst: str) -> None:
                replace_attempts["n"] += 1
                if replace_attempts["n"] == 1:
                    raise PermissionError("simulated Windows AV lock")
                real_replace(src, dst)

            with mock.patch.object(org_bus, "call_cs", side_effect=fake_call_cs), mock.patch.object(
                org_bus.os, "replace", side_effect=flaky_replace
            ), mock.patch.object(org_bus.time, "sleep"):
                res, rc = org_bus.rebind_children(
                    manifest_path=fx["manifest"],
                    new_parent_cid="cid-next",
                )

            # Partial notify failure returns exit 1 WITHOUT rolling back committed atomic writes.
            self.assertEqual(rc, 1)
            self.assertGreaterEqual(replace_attempts["n"], 2)
            self.assertEqual(len(calls), 2)
            for method, payload in calls:
                self.assertEqual(method, "SendMessage")
                text = payload["message"][0]["text"]
                self.assertIn("[L0 REBIND — DO NOT REPLY]", text)
                self.assertIn("cid-next", text)
            self.assertEqual(len(res["notify_errors"]), 1)
            self.assertEqual(res["notify_errors"][0]["conversation_id"], "cid-b")
            # Atomic writes remained committed
            self.assertEqual(
                json.loads(fx["manifest"].read_text(encoding="utf-8"))["parent_conversation_id"],
                "cid-next",
            )
            self.assertEqual(
                json.loads(fx["card_b"].read_text(encoding="utf-8"))["parent_conversation_id"],
                "cid-next",
            )
            rebound_map = {r["slot"]: r["notified"] for r in res["rebound"]}
            self.assertEqual(rebound_map, {"slot_a": True, "slot_b": False})


class TestHooksPortfolioPulseAndImpulseGate(unittest.TestCase):
    """#69(a): Real subprocess stdin/stdout tests for `hooks/fractal_topology_guard.py`."""

    def _setup_shifts(self, root: pathlib.Path, count: int) -> pathlib.Path:
        shifts_dir = root / "shifts"
        shifts_dir.mkdir(parents=True, exist_ok=True)
        for i in range(count):
            _write_json(
                shifts_dir / f"cid-{i}.json",
                {"conversation_id": f"cid-{i}", "status": "active"},
            )
        return shifts_dir

    def test_portfolio_pulse_merge_train_vs_same_scope_vs_l2_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            # 1. Distinct scopes/PRs + >= 2 active shifts -> calm merge-train notice
            repo_train = root / "repo_train"
            _init_git_repo(
                repo_train,
                [
                    "fix(hooks): handle BOM (#101)",
                    "fix(metrics): null cost guard (#102)",
                    "fix(org_bus): dedupe card paths (#103)",
                ],
            )
            shifts_train = self._setup_shifts(root / "st_train", 2)
            _write_json(
                repo_train / ".ops" / "fractalpus.json",
                {"paths": {"shifts_dir": str(shifts_train)}},
            )
            proc_train, data_train = _run_hook(
                _TOPOLOGY_HOOK_PY,
                {"cwd": str(repo_train), "level": "L1", "invocationNum": 0},
            )
            self.assertEqual(proc_train.returncode, 0, proc_train.stderr)
            msg_train = data_train["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("[PORTFOLIO PULSE: merge-train active", msg_train)
            self.assertNotIn("[PORTFOLIO PULSE WARNING]", msg_train)

            # 2. Same scope repeated 3x even with >= 2 active shifts -> thrashing WARNING
            repo_thrash = root / "repo_thrash"
            _init_git_repo(
                repo_thrash,
                [
                    "fix(org_bus): patch one (#201)",
                    "fix(org_bus): patch two (#202)",
                    "fix(org_bus): patch three (#203)",
                ],
            )
            shifts_thrash = self._setup_shifts(root / "st_thrash", 3)
            _write_json(
                repo_thrash / ".ops" / "fractalpus.json",
                {"paths": {"shifts_dir": str(shifts_thrash)}},
            )
            proc_thrash, data_thrash = _run_hook(
                _TOPOLOGY_HOOK_PY,
                {"cwd": str(repo_thrash), "level": "L1", "invocationNum": 0},
            )
            self.assertEqual(proc_thrash.returncode, 0, proc_thrash.stderr)
            msg_thrash = data_thrash["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("[PORTFOLIO PULSE WARNING]", msg_thrash)
            self.assertIn("repeated_scope=org_bus", msg_thrash)

            # 3. L2 invocationNum=0 -> L2->L3 guard reminder WITHOUT [PORTFOLIO PULSE; invocationNum=1 -> {}
            proc_l2, data_l2 = _run_hook(
                _TOPOLOGY_HOOK_PY,
                {"cwd": str(repo_thrash), "level": "L2", "invocationNum": 0},
            )
            self.assertEqual(proc_l2.returncode, 0, proc_l2.stderr)
            msg_l2 = data_l2["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("[FRACTAL-TOPOLOGY GUARD]", msg_l2)
            self.assertIn("launch-one --level L3", msg_l2)
            self.assertIn("[PORTFOLIO PULSE WARNING]", msg_l2)
            proc_l2_next, data_l2_next = _run_hook(
                _TOPOLOGY_HOOK_PY,
                {"cwd": str(repo_thrash), "level": "L2", "invocationNum": 1},
            )
            self.assertEqual(proc_l2_next.returncode, 0, proc_l2_next.stderr)
            self.assertEqual(data_l2_next, {})

    def test_impulse_gate_subprocess_advisory_and_healthy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td) / "ws"
            repo.mkdir()
            _write_json(
                repo / ".ops" / "fractalpus.json",
                {"topology": {"l2_enforce_mode": "nudge", "l2_direct_edit_soft_limit": 2}},
            )
            target = str(repo / "src" / "mod.py")

            for pattern_code in (
                "time.sleep(5)",
                "use_fallback = True",
                "# temporary workaround",
            ):
                proc, data = _run_hook(
                    _TOPOLOGY_HOOK_PY,
                    {
                        "cwd": str(repo),
                        "level": "L2",
                        "toolCall": {
                            "name": "edit_file",
                            "args": {"Path": target, "Target": "pass", "Replacement": pattern_code},
                        },
                    },
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(data.get("terminationBehavior"), "")
                msg = data["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("[IMPULSE-GATE — CURE THE SOURCE]", msg)
                self.assertEqual(len(msg.splitlines()), 4)

            # gh pr create -> advisory 3-line audit
            proc_pr, data_pr = _run_hook(
                _TOPOLOGY_HOOK_PY,
                {
                    "cwd": str(repo),
                    "level": "L2",
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "gh pr create --title 'wave5'"},
                    },
                },
            )
            self.assertEqual(proc_pr.returncode, 0, proc_pr.stderr)
            self.assertEqual(data_pr.get("terminationBehavior"), "")
            pr_msg = data_pr["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("[IMPULSE-GATE — CURE THE SOURCE]", pr_msg)
            self.assertIn("gh pr create", pr_msg)

            # Healthy L2 edit without impulse patterns -> allow (no injectSteps)
            proc_ok, data_ok = _run_hook(
                _TOPOLOGY_HOOK_PY,
                {
                    "cwd": str(repo),
                    "level": "L2",
                    "toolCall": {
                        "name": "edit_file",
                        "args": {"Path": target, "Target": "x = 1", "Replacement": "x = 2"},
                    },
                },
            )
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
            self.assertNotIn("injectSteps", data_ok)
            self.assertEqual(data_ok, {"decision": "allow"})

            # Healthy Codex-shape L2 edit -> {}
            proc_cdx, data_cdx = _run_hook(
                _TOPOLOGY_HOOK_PY,
                {
                    "cwd": str(repo),
                    "level": "L2",
                    "tool_name": "edit_file",
                    "tool_input": {"Path": target, "Target": "x = 1", "Replacement": "x = 2"},
                },
            )
            self.assertEqual(proc_cdx.returncode, 0, proc_cdx.stderr)
            self.assertEqual(data_cdx, {})


class TestSessionStartOfflineUpdateBanner(unittest.TestCase):
    """#69(b): Real subprocess tests + offline AST/runtime guarantees for `hooks/session_start.py`."""

    def _init_ops_workspace(self, root: pathlib.Path, current_text: str = "# Board\nAll good.") -> pathlib.Path:
        ops = root / ".ops"
        ops.mkdir(parents=True, exist_ok=True)
        (ops / "CURRENT.md").write_text(current_text, encoding="utf-8")
        _write_json(
            ops / "MISSION.json",
            {
                "status": "active",
                "scope_repo": ".",
                "revision": 1,
                "authorized_by": "human",
                "superseded_by": None,
                "updated_utc": "2026-12-19T00:00:00Z",
            },
        )
        return ops

    def test_update_banner_positive_negative_bom_and_truncation_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            # Uninitialized repo (no .ops/) -> {}
            plain = root / "plain"
            plain.mkdir()
            proc_plain, data_plain = _run_hook(_SESSION_START_PY, {"cwd": str(plain)})
            self.assertEqual(proc_plain.returncode, 0, proc_plain.stderr)
            self.assertEqual(data_plain, {})

            ws = root / "ws"
            ops = self._init_ops_workspace(ws)
            lock_path = ops / "fractalpus.lock.json"

            # Positive SemVer upgrades
            for inst, latest, expect in (
                ("1.1.0", "1.2.0", "[FRACTALPUS UPDATE AVAILABLE: 1.1.0 -> 1.2.0]"),
                ("1.2.0-rc.1", "1.2.0", "[FRACTALPUS UPDATE AVAILABLE: 1.2.0-rc.1 -> 1.2.0]"),
            ):
                _write_json(lock_path, {"installed_version": inst, "latest_version": latest})
                proc, data = _run_hook(_SESSION_START_PY, {"cwd": str(ws)})
                self.assertEqual(proc.returncode, 0, proc.stderr)
                msg = data["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn(expect, msg)

            # Negative / suppression cases (all exit 0, no banner)
            suppressed_contents = [
                json.dumps({"installed_version": "1.2.0", "latest_version": "1.2.0"}),
                json.dumps({"installed_version": "2.0.0", "latest_version": "1.2.0"}),
                json.dumps({"installed_version": "1.2.0", "latest_version": "1.2.0-rc.1"}),
                json.dumps({"installed_version": "1.2.0+build.1", "latest_version": "1.2.0+build.2"}),
                json.dumps({"installed_version": "1.2.0", "latest_version": "1.2.0", "update_available": True}),
                "{not-json",
                json.dumps(["not", "a", "dict"]),
                "\ufeff" + json.dumps({"installed_version": "1.2.0", "latest_version": "1.2.0"}),
            ]
            for raw in suppressed_contents:
                lock_path.write_text(raw, encoding="utf-8")
                proc, data = _run_hook(_SESSION_START_PY, {"cwd": str(ws)})
                self.assertEqual(proc.returncode, 0, proc.stderr)
                msg = data["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertNotIn("FRACTALPUS UPDATE AVAILABLE", msg, raw)

            # Missing lock file -> clean exit 0, no banner
            lock_path.unlink()
            proc_miss, data_miss = _run_hook(_SESSION_START_PY, {"cwd": str(ws)})
            self.assertEqual(proc_miss.returncode, 0, proc_miss.stderr)
            self.assertNotIn("FRACTALPUS UPDATE AVAILABLE", data_miss["injectSteps"][0]["systemMessage"]["systemMessage"])

            # UTF-8 BOM on valid upgrade emits banner cleanly
            _write_json(lock_path, {"installed_version": "1.1.0", "latest_version": "1.2.0"}, bom=True)
            proc_bom, data_bom = _run_hook(_SESSION_START_PY, {"cwd": str(ws)})
            self.assertEqual(proc_bom.returncode, 0, proc_bom.stderr)
            self.assertIn(
                "[FRACTALPUS UPDATE AVAILABLE: 1.1.0 -> 1.2.0]",
                data_bom["injectSteps"][0]["systemMessage"]["systemMessage"],
            )

            # Banner survives large CURRENT.md truncation
            (ops / "CURRENT.md").write_text("Z" * 8000, encoding="utf-8")
            proc_trunc, data_trunc = _run_hook(_SESSION_START_PY, {"cwd": str(ws)})
            self.assertEqual(proc_trunc.returncode, 0, proc_trunc.stderr)
            msg_trunc = data_trunc["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("[FRACTALPUS UPDATE AVAILABLE: 1.1.0 -> 1.2.0]", msg_trunc)
            self.assertIn("truncated at", msg_trunc)

    def test_session_start_has_zero_network_or_subprocess_imports_and_calls(self) -> None:
        source = _SESSION_START_PY.read_text(encoding="utf-8-sig")
        tree = ast.parse(source, filename=str(_SESSION_START_PY))
        forbidden = {"urllib", "http", "socket", "ssl", "subprocess", "requests"}
        found: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    if top in forbidden:
                        found.add(top)
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".", 1)[0]
                if top in forbidden:
                    found.add(top)
        self.assertEqual(found, set(), f"Forbidden imports in session_start.py: {sorted(found)}")

        # Runtime monkeypatch proof: executing build_session_injection triggers zero socket/subprocess calls
        mod = _load_module_from_path("session_start_offline_check", _SESSION_START_PY)
        with tempfile.TemporaryDirectory() as td:
            ws = pathlib.Path(td)
            ops = self._init_ops_workspace(ws)
            _write_json(ops / "fractalpus.lock.json", {"installed_version": "1.1.0", "latest_version": "1.2.0"})
            import socket as _socket

            with mock.patch.object(_socket, "socket", side_effect=AssertionError("network forbidden")), mock.patch.object(
                subprocess, "run", side_effect=AssertionError("subprocess forbidden")
            ), mock.patch.object(
                subprocess, "Popen", side_effect=AssertionError("subprocess forbidden")
            ):
                out = mod.build_session_injection({"cwd": str(ws)})
            self.assertIn(
                "[FRACTALPUS UPDATE AVAILABLE: 1.1.0 -> 1.2.0]",
                out["injectSteps"][0]["systemMessage"]["systemMessage"],
            )


class TestRsiMetricsScorecards(unittest.TestCase):
    """#70: `rsi_metrics.py` per-role scorecards & banned-model-safe `role_overrides`."""

    def setUp(self) -> None:
        self._iso_tmp = tempfile.TemporaryDirectory()
        self._iso_root = pathlib.Path(self._iso_tmp.name)
        self._iso_env = _isolated_policy_env(self._iso_root)
        self._env_patch = mock.patch.dict(os.environ, self._iso_env, clear=False)
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._iso_tmp.cleanup()

    def test_cli_json_markdown_and_min_samples_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ops = pathlib.Path(td) / "ops"
            ops.mkdir()
            convs: list[dict[str, Any]] = []

            # 4 researcher runs on l2 tier (lightweight, all completed) -> downgrade recommendation to worker
            # Partial cost/tokens: one 0.0, one 0.25, two omitted (None)
            for i in range(4):
                card_dir = ops / "w1" / f"res_{i}"
                _write_json(
                    card_dir / "pcp_card.json",
                    {
                        "schema_version": "1.0",
                        "conversation_id": f"cid-res-{i}",
                        "level": "L2",
                        "role": "researcher",
                        "slot": f"res_{i}",
                    },
                )
                deliv = card_dir / "deliverable.md"
                deliv.write_text("# Done\n", encoding="utf-8")
                done: dict[str, Any] = {
                    "slot": f"res_{i}",
                    "status": "completed",
                    "conversation_id": f"cid-res-{i}",
                    "deliverable_path": str(deliv),
                    "completed_utc": f"2026-12-19T0{i}:03:00Z",
                    "steps": 15 + i,
                    "compactions": 0,
                }
                if i == 0:
                    done["cost_usd"] = 0.0
                    done["tokens"] = 0
                elif i == 1:
                    done["cost_usd"] = 0.25
                    done["tokens"] = 1000
                _write_json(card_dir / "DONE.json", done)
                convs.append(
                    {
                        "slot": f"res_{i}",
                        "conversation_id": f"cid-res-{i}",
                        "effective_model_arg": "gemini-helium-medium",
                        "launch_utc": f"2026-12-19T0{i}:00:00Z",
                        "output_dir": str(card_dir),
                        "pcp_level": "L2",
                        "pcp_role": "researcher",
                    }
                )

            # 1 in-progress architect run (no cost/tokens -> strict None, low confidence)
            arc_dir = ops / "w1" / "arc_0"
            _write_json(
                arc_dir / "pcp_card.json",
                {
                    "schema_version": "1.0",
                    "conversation_id": "cid-arc-0",
                    "level": "L2",
                    "role": "architect",
                    "slot": "arc_0",
                    "model": "gemini-helium-high",
                    "status": "running",
                },
            )
            convs.append(
                {
                    "slot": "arc_0",
                    "conversation_id": "cid-arc-0",
                    "effective_model_arg": "gemini-helium-high",
                    "launch_utc": "2026-12-19T04:00:00Z",
                    "output_dir": str(arc_dir),
                    "pcp_level": "L2",
                    "pcp_role": "architect",
                }
            )
            _write_json(ops / "MANIFEST_W1.json", {"project_id": "demo", "conversations": convs})

            # --min-samples 0 -> exit 2
            p_bad = _run_py(_RSI_METRICS_PY, ["--ops-dir", str(ops), "--min-samples", "0"])
            self.assertEqual(p_bad.returncode, 2, p_bad.stderr)

            # --json
            p_json = _run_py(_RSI_METRICS_PY, ["--ops-dir", str(ops), "--json", "--min-samples", "3"])
            self.assertEqual(p_json.returncode, 0, p_json.stderr)
            report = json.loads(p_json.stdout)
            # Backward-compat top-level keys preserved
            for key in ("overall", "root", "waves", "recommendations", "shifts"):
                self.assertIn(key, report)
            self.assertIn("role_scorecards", report)
            self.assertIn("recommended_role_overrides", report)

            res_sc = report["role_scorecards"]["researcher"]
            self.assertEqual(res_sc["sample_size"], 4)
            self.assertEqual(res_sc["terminal_count"], 4)
            self.assertEqual(res_sc["success_rate"], 1.0)
            self.assertEqual(res_sc["cost_usd"]["recorded"], 2)
            self.assertAlmostEqual(res_sc["cost_usd"]["total"], 0.25)
            self.assertAlmostEqual(res_sc["cost_usd"]["mean"], 0.125)
            self.assertEqual(res_sc["tokens"], {"recorded": 2, "total": 1000, "mean": 500.0})
            self.assertEqual(res_sc["confidence"], "medium")
            self.assertEqual(res_sc["recommended_tier"], "worker")

            arc_sc = report["role_scorecards"]["architect"]
            self.assertEqual(arc_sc["sample_size"], 1)
            self.assertEqual(arc_sc["terminal_count"], 0)
            self.assertIsNone(arc_sc["success_rate"])
            self.assertEqual(arc_sc["cost_usd"], {"recorded": 0, "total": None, "mean": None})
            self.assertEqual(arc_sc["tokens"], {"recorded": 0, "total": None, "mean": None})
            self.assertEqual(arc_sc["confidence"], "low")

            # --markdown
            p_md = _run_py(_RSI_METRICS_PY, ["--ops-dir", str(ops), "--markdown", "--min-samples", "3"])
            self.assertEqual(p_md.returncode, 0, p_md.stderr)
            self.assertIn("## Per-Role Scorecards", p_md.stdout)
            self.assertIn("`researcher`", p_md.stdout)

    def test_scorecards_confidence_escalation_and_banned_model_enforcement(self) -> None:
        # High confidence (10 failing runs on worker -> escalate to l2)
        recs: list[dict[str, Any]] = []
        for i in range(10):
            r = rsi_metrics._new_record(f"b-{i}")
            r.update(
                {
                    "role": "builder",
                    "model": "gemini-flash",
                    "status": "failed" if i < 6 else "completed",
                    "steps": 40,
                    "compactions": 1.0,
                }
            )
            recs.append(r)
        # Mixed 0.0 vs None
        recs[0]["cost_usd"] = 0.0
        recs[0]["tokens"] = 0

        scs = rsi_metrics.build_role_scorecards(recs, min_samples=3)
        bld = scs["builder"]
        self.assertEqual(bld["confidence"], "high")
        self.assertEqual(bld["success_rate"], 0.4)
        self.assertEqual(bld["recommended_tier"], "l2")
        self.assertEqual(bld["cost_usd"], {"recorded": 1, "total": 0.0, "mean": 0.0})
        self.assertEqual(bld["tokens"], {"recorded": 1, "total": 0, "mean": 0.0})

        # Never recommend any banned model (carbon, neon-xhigh, flash-lite, claude, anthropic)
        for banned in (
            "gemini-4-carbon-high",
            "gemini-4-neon-xhigh",
            "gemini-flash-lite",
            "claude-sonnet",
            "anthropic-opus",
        ):
            cards = {
                "builder": {
                    "role": "builder",
                    "sample_size": 5,
                    "terminal_count": 5,
                    "success_rate": 1.0,
                    "recommended_tier": banned,
                }
            }
            ov = rsi_metrics.recommend_role_overrides(cards, min_samples=3)
            self.assertEqual(ov["role_overrides"], {}, f"Banned model leaked: {banned}")

    def test_host_unban_user_config_cannot_override_isolated_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_home = root / "host_home"
            permissive_payload = {
                "banned_models": [],
                "banned_models_mode": "replace",
                "allow_overrides": True,
                "models": {
                    "banned": [],
                    "banned_mode": "replace",
                    "allow_overrides": True,
                },
            }
            _write_json(fake_home / ".fractalpus" / "config.json", permissive_payload)
            _write_json(fake_home / ".config" / "fractalpus" / "config.json", permissive_payload)

            fixture_user_cfg = _write_json(root / "fixture" / "user_config.json", {})
            iso_env = _isolated_policy_env(
                root,
                home_dir=fake_home,
                user_config=fixture_user_cfg,
            )
            with mock.patch.dict(os.environ, iso_env, clear=False):
                for banned in (
                    "gemini-4-carbon-high",
                    "gemini-4-neon-xhigh",
                    "gemini-flash-lite",
                    "claude-sonnet",
                    "anthropic-opus",
                ):
                    cards = {
                        "builder": {
                            "role": "builder",
                            "sample_size": 5,
                            "terminal_count": 5,
                            "success_rate": 1.0,
                            "recommended_tier": banned,
                        }
                    }
                    ov = rsi_metrics.recommend_role_overrides(cards, min_samples=3)
                    self.assertEqual(ov["role_overrides"], {}, f"Host user config unbanned: {banned}")


class TestTypedBlackboardCli(unittest.TestCase):
    """#70: Real CLI subprocess tests for typed schema-validated blackboard."""

    def test_board_post_read_typed_legacy_filters_and_rejections(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bb_dir = str(pathlib.Path(td) / "bb")

            typed_cases = [
                ("contract", "active", {"boundary": "scripts/gh_board.py", "owner": "l2_int", "frozen": True}),
                ("blocker", "open", {"blocked_slot": "l2_b", "owner": "l1", "issue": "#70"}),
                ("discovery", "resolved", {"evidence": "rc=0", "file_line": "scripts/org_bus.py:1", "confidence": "high"}),
                ("graveyard", "superseded", {"hypothesis": "poll loop", "falsified_by": "timeout test"}),
            ]
            for kind, status, payload in typed_cases:
                p = _run_py(
                    _ORG_BUS_PY,
                    [
                        "board-post",
                        "--scope",
                        "wave5",
                        "--kind",
                        kind,
                        "--status",
                        status,
                        "--message",
                        f"entry for {kind}",
                        "--payload-json",
                        json.dumps(payload),
                        "--strict-schema",
                        "--blackboard-dir",
                        bb_dir,
                    ],
                )
                self.assertEqual(p.returncode, 0, f"{kind}: {p.stderr}")
                posted = json.loads(p.stdout)
                self.assertEqual(posted["kind"], kind)
                self.assertEqual(posted["status"], status)
                self.assertEqual(posted["payload"], payload)

            # Legacy kinds stay backward compatible
            for legacy in ("note", "warning", "unblock"):
                p = _run_py(
                    _ORG_BUS_PY,
                    [
                        "board-post",
                        "--scope",
                        "wave5",
                        "--kind",
                        legacy,
                        "--message",
                        f"legacy {legacy}",
                        "--blackboard-dir",
                        bb_dir,
                    ],
                )
                self.assertEqual(p.returncode, 0, f"{legacy}: {p.stderr}")

            # Filter via --type, --kind, --status, --json
            p_type = _run_py(
                _ORG_BUS_PY,
                ["board-read", "--scope", "wave5", "--type", "graveyard", "--json", "--blackboard-dir", bb_dir],
            )
            self.assertEqual(p_type.returncode, 0, p_type.stderr)
            self.assertEqual([e["kind"] for e in json.loads(p_type.stdout)], ["graveyard"])

            p_kind_status = _run_py(
                _ORG_BUS_PY,
                [
                    "board-read",
                    "--scope",
                    "wave5",
                    "--kind",
                    "blocker",
                    "--status",
                    "open",
                    "--blackboard-dir",
                    bb_dir,
                ],
            )
            self.assertEqual(p_kind_status.returncode, 0, p_kind_status.stderr)
            self.assertEqual(len(json.loads(p_kind_status.stdout)), 1)

            # Rejections -> exit 2
            bad_invocations = [
                ["board-post", "--scope", "wave5", "--kind", "bogus", "--message", "x", "--blackboard-dir", bb_dir],
                ["board-post", "--scope", "wave5", "--kind", "note", "--status", "weird", "--message", "x", "--blackboard-dir", bb_dir],
                ["board-post", "--scope", "wave5", "--kind", "note", "--payload-json", "{bad", "--message", "x", "--blackboard-dir", bb_dir],
                ["board-post", "--scope", "wave5", "--kind", "contract", "--payload-json", json.dumps({"other": 1}), "--strict-schema", "--message", "x", "--blackboard-dir", bb_dir],
                ["board-read", "--scope", "wave5", "--kind", "contract", "--type", "blocker", "--blackboard-dir", bb_dir],
            ]
            for argv in bad_invocations:
                p_err = _run_py(_ORG_BUS_PY, argv)
                self.assertEqual(p_err.returncode, 2, f"Expected exit 2 for {argv}, got {p_err.returncode}: {p_err.stderr}")

    def test_blackboard_same_second_monotonic_ordering(self) -> None:
        """Rapid-fire posts in the same second/clock tick preserve strict insertion order."""
        import secrets

        with tempfile.TemporaryDirectory() as td:
            bb_dir = str(pathlib.Path(td) / "bb")
            frozen_ns = 1_797_649_913_123_456_789  # 2026-12-19T03:11:53Z
            # Deliberately emit descending hex tokens so filename token tie-breaking would reverse order.
            tokens = [f"{0xFFFF0000 - i:08x}" for i in range(20)]

            posted_ids: list[str] = []
            with mock.patch.object(org_bus, "_BLACKBOARD_LAST_NS", 0), mock.patch.object(
                org_bus, "_BLACKBOARD_SEQ", 0
            ):
                with mock.patch.object(org_bus.time, "time_ns", return_value=frozen_ns), mock.patch.object(
                    secrets, "token_hex", side_effect=tokens
                ):
                    for i in range(20):
                        entry = org_bus.blackboard_post(
                            scope="same-tick",
                            kind="note",
                            message=f"entry-{i}",
                            author="sniper",
                            blackboard_dir=bb_dir,
                        )
                        self.assertTrue(entry["id"].startswith("bb-20261219T031153Z-"))
                        self.assertEqual(entry["created_utc"], "2026-12-19T03:11:53Z")
                        self.assertIsInstance(entry["created_ns"], int)
                        self.assertIsInstance(entry["created_seq"], int)
                        posted_ids.append(entry["id"])

                entries = org_bus.blackboard_read(scope="same-tick", blackboard_dir=bb_dir)
                self.assertEqual([e["id"] for e in entries], posted_ids)

                # Backward clock step (NTP rollback) must still append strictly after prior entries.
                with mock.patch.object(org_bus.time, "time_ns", return_value=frozen_ns - 5_000_000_000), mock.patch.object(
                    secrets, "token_hex", return_value="00000001"
                ):
                    rolled = org_bus.blackboard_post(
                        scope="same-tick",
                        kind="note",
                        message="after-ntp-rollback",
                        author="sniper",
                        blackboard_dir=bb_dir,
                    )
                posted_ids.append(rolled["id"])
                entries_after = org_bus.blackboard_read(scope="same-tick", blackboard_dir=bb_dir)
                self.assertEqual([e["id"] for e in entries_after], posted_ids)

            # Legacy entries without created_ns/created_seq remain readable and sort cleanly by (created_utc, filename).
            legacy_dir = pathlib.Path(bb_dir) / "legacy"
            legacy_dir.mkdir(parents=True, exist_ok=True)
            _write_json(
                legacy_dir / "20261219T031153Z_100_1_aaaa1111.json",
                {
                    "id": "bb-20261219T031153Z-aaaa1111",
                    "scope": "legacy",
                    "kind": "note",
                    "message": "legacy-first",
                    "created_utc": "2026-12-19T03:11:53Z",
                    "tags": [],
                },
            )
            _write_json(
                legacy_dir / "20261219T031153Z_200_1_00001111.json",
                {
                    "id": "bb-20261219T031153Z-00001111",
                    "scope": "legacy",
                    "kind": "note",
                    "message": "legacy-second",
                    "created_utc": "2026-12-19T03:11:53Z",
                    "tags": [],
                },
            )
            legacy_entries = org_bus.blackboard_read(scope="legacy", blackboard_dir=bb_dir)
            self.assertEqual(
                [e["id"] for e in legacy_entries],
                ["bb-20261219T031153Z-aaaa1111", "bb-20261219T031153Z-00001111"],
            )


class TestHonestyLadderAndBrooksTopology(unittest.TestCase):
    """Human v1.2.0: `DONE.json` honesty ladder + Brooks's Law topology checks."""

    def test_done_honesty_ladder_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            # 1. Legacy bare DONE.json stays valid
            bare_deliv = root / "bare.md"
            bare_deliv.write_text("# Deliverable\nSummary notes.\n", encoding="utf-8")
            bare_done = _write_json(
                root / "bare" / "DONE.json",
                {
                    "slot": "l2_bare",
                    "status": "completed",
                    "conversation_id": "cid-bare",
                    "deliverable_path": str(bare_deliv),
                    "completed_utc": "2026-12-19T00:00:00Z",
                },
            )
            p_bare = _run_py(_ORG_BUS_PY, ["validate", "--kind", "done", "--file", str(bare_done)])
            self.assertEqual(p_bare.returncode, 0, p_bare.stdout + p_bare.stderr)
            self.assertTrue(json.loads(p_bare.stdout)["valid"])

            # 2. unit_verified + activated_live: false -> valid with warnings
            unit_done = _write_json(
                root / "unit" / "DONE.json",
                {
                    "slot": "l2_unit",
                    "status": "completed",
                    "conversation_id": "cid-unit",
                    "deliverable_path": str(bare_deliv),
                    "completed_utc": "2026-12-19T00:00:00Z",
                    "verification_tier": "unit_verified",
                    "activated_live": False,
                },
            )
            p_unit = _run_py(_ORG_BUS_PY, ["validate", "--kind", "done", "--file", str(unit_done)])
            self.assertEqual(p_unit.returncode, 0, p_unit.stdout + p_unit.stderr)
            unit_out = json.loads(p_unit.stdout)
            self.assertTrue(unit_out["valid"])
            self.assertGreaterEqual(len(unit_out["warnings"]), 1)

            # 3. live_verified + activated_live: true + capability_accounting + receipt-first deliverable -> signal_first True, zero warnings
            sig_deliv = root / "sig.md"
            sig_deliv.write_text(
                "# Receipts\n"
                "- Commit: 463ab17\n"
                "- Diff: 2 files changed, 18 insertions(+)\n"
                "- Tests: pytest 120 passed, exit code 0\n",
                encoding="utf-8",
            )
            live_done = _write_json(
                root / "live" / "DONE.json",
                {
                    "slot": "l2_live",
                    "status": "completed",
                    "conversation_id": "cid-live",
                    "deliverable_path": str(sig_deliv),
                    "completed_utc": "2026-12-19T00:00:00Z",
                    "verification_tier": "live_verified",
                    "activated_live": True,
                    "capability_accounting": [
                        {"removed_capability": "legacy flag", "new_home": "scripts/gh_board.py:apply_wave_plan"}
                    ],
                },
            )
            p_live = _run_py(_ORG_BUS_PY, ["validate", "--kind", "done", "--file", str(live_done)])
            self.assertEqual(p_live.returncode, 0, p_live.stdout + p_live.stderr)
            live_out = json.loads(p_live.stdout)
            self.assertTrue(live_out["valid"])
            self.assertTrue(live_out["signal_first"])
            self.assertEqual(live_out["warnings"], [])

            # 4. Celebratory receipt-free deliverable -> flags Productivity Theater (signal_first False)
            theater_deliv = root / "theater.md"
            theater_deliv.write_text(
                "# Update\n"
                "We have successfully completed this comprehensive solution seamlessly.\n"
                "Everything looks great and rock-solid!\n",
                encoding="utf-8",
            )
            theater_done = _write_json(
                root / "theater" / "DONE.json",
                {
                    "slot": "l2_theater",
                    "status": "completed",
                    "conversation_id": "cid-theater",
                    "deliverable_path": str(theater_deliv),
                    "completed_utc": "2026-12-19T00:00:00Z",
                    "verification_tier": "live_verified",
                    "activated_live": True,
                },
            )
            p_th = _run_py(_ORG_BUS_PY, ["validate", "--kind", "done", "--file", str(theater_done)])
            self.assertEqual(p_th.returncode, 0, p_th.stdout + p_th.stderr)
            th_out = json.loads(p_th.stdout)
            self.assertFalse(th_out["signal_first"])
            self.assertGreaterEqual(len(th_out["warnings"]), 1)

            # 5. Invalid verification_tier -> fails closed (exit 1)
            bad_done = _write_json(
                root / "bad" / "DONE.json",
                {
                    "slot": "l2_bad",
                    "status": "completed",
                    "conversation_id": "cid-bad",
                    "deliverable_path": str(sig_deliv),
                    "completed_utc": "2026-12-19T00:00:00Z",
                    "verification_tier": "vibes_verified",
                },
            )
            p_bad = _run_py(_ORG_BUS_PY, ["validate", "--kind", "done", "--file", str(bad_done)])
            self.assertEqual(p_bad.returncode, 1, p_bad.stdout + p_bad.stderr)
            self.assertFalse(json.loads(p_bad.stdout)["valid"])

    def test_brooks_law_topology_and_strict_launch_cli(self) -> None:
        # Duplicate role+issue without disjoint globs
        dup_warnings = org_bus.evaluate_manifest_topology(
            {
                "epic_issue": "67",
                "conversations": [
                    {"slot": "b1", "role": "builder", "ticket_issue": "70", "owned_globs": []},
                    {"slot": "b2", "role": "builder", "ticket_issue": "70", "owned_globs": []},
                ],
            }
        )
        self.assertTrue(dup_warnings)

        # Disjoint builders pass cleanly
        clean_warnings = org_bus.evaluate_manifest_topology(
            {
                "epic_issue": "67",
                "conversations": [
                    {"slot": "b1", "role": "builder", "ticket_issue": "68", "owned_globs": ["scripts/org_bus.py"]},
                    {"slot": "b2", "role": "builder", "ticket_issue": "69", "owned_globs": ["hooks/*.py"]},
                ],
            }
        )
        self.assertEqual(clean_warnings, [])

        # Real CLI subprocess `org_bus.py launch --strict-topology` fails closed (exit 2)
        with tempfile.TemporaryDirectory() as td:
            manifest = _write_json(
                pathlib.Path(td) / "manifest.json",
                {
                    "project_id": "demo",
                    "epic_issue": "67",
                    "conversations": [
                        {
                            "slot": "b1",
                            "role": "builder",
                            "level": "L2",
                            "title": "Builder 1",
                            "workspace_root": td,
                            "brief_file": str(pathlib.Path(td) / "b1.md"),
                            "output_dir": str(pathlib.Path(td) / "o1"),
                            "conversation_id": "cid-b1",
                            "status": "active",
                            "owned_globs": [],
                        },
                        {
                            "slot": "b2",
                            "role": "builder",
                            "level": "L2",
                            "title": "Builder 2",
                            "workspace_root": td,
                            "brief_file": str(pathlib.Path(td) / "b2.md"),
                            "output_dir": str(pathlib.Path(td) / "o2"),
                            "owned_globs": [],
                        },
                    ],
                },
            )
            p_strict = _run_py(
                _ORG_BUS_PY,
                [
                    "launch",
                    "--manifest",
                    str(manifest),
                    "--slot",
                    "b2",
                    "--no-gh-issue",
                    "--strict-topology",
                ],
            )
            self.assertEqual(p_strict.returncode, 2, p_strict.stdout + p_strict.stderr)
            self.assertIn("topology_warnings", p_strict.stderr)
            self.assertIn("unscoped_parallel_builders", p_strict.stderr)


class TestGhBoardApplyPlanPreflight(unittest.TestCase):
    """Human v1.2.0: `gh_board.py apply-plan` label pre-flight & legacy mock compat."""

    def _sample_plan(self) -> dict[str, Any]:
        return {
            "repo": "acme/demo",
            "epics": [
                {
                    "key": "ep",
                    "title": "Wave 5 Epic",
                    "labels": ["type:epic", "priority:P1"],
                    "status": "in-progress",
                    "sub_issues": [
                        {
                            "key": "s1",
                            "title": "Research slice",
                            "labels": ["type:research"],
                            "status": "ready",
                        }
                    ],
                }
            ],
        }

    def test_cli_dry_run_reports_required_labels_with_zero_gh_calls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plan_path = _write_json(pathlib.Path(td) / "plan.json", self._sample_plan())
            fake_bin = pathlib.Path(td) / "empty_bin"
            fake_bin.mkdir()
            # Override PATH so `gh` cannot possibly be invoked; --dry-run must still succeed.
            proc = _run_py(
                _GH_BOARD_PY,
                ["apply-plan", "--file", str(plan_path), "--repo", "acme/demo", "--dry-run"],
                env={"PATH": str(fake_bin)},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertTrue(data["dry_run"])
            self.assertEqual(
                data["required_labels"],
                ["priority:P1", "status:in-progress", "status:ready", "type:epic", "type:research"],
            )

    def test_apply_wave_plan_preflight_auto_create_and_fail_closed(self) -> None:
        plan = self._sample_plan()
        call_log: list[list[str]] = []
        created_num = {"n": 10}
        nodes: dict[int, dict[str, Any]] = {}

        def fake_run(args: list[str], stdin_text: str | None = None) -> str:
            call_log.append(list(args))
            if args[:2] == ["label", "list"]:
                return json.dumps([{"name": "type:epic"}, {"name": "priority:P1"}, {"name": "status:ready"}, {"name": "status:in-progress"}])
            if args[:2] == ["label", "create"]:
                return ""
            if args[:2] == ["issue", "create"]:
                n = created_num["n"]
                created_num["n"] += 1
                nodes[n] = {"id": f"N_{n}", "number": n, "title": "t", "labels": [], "url": f"https://example.invalid/issues/{n}"}
                return nodes[n]["url"]
            if args[:2] == ["issue", "view"]:
                return json.dumps(nodes[int(args[2])])
            if args[:2] == ["issue", "edit"]:
                return ""
            raise AssertionError(f"Unexpected gh call: {args}")

        def fake_gql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
            return {"data": {"addSubIssue": {}}}

        # 1. preflight_labels=True, auto_create_labels=True creates type:research BEFORE first issue create
        res = gh_board.apply_wave_plan(
            plan,
            repo="acme/demo",
            dry_run=False,
            preflight_labels=True,
            auto_create_labels=True,
            runner=fake_run,
            gql=fake_gql,
        )
        self.assertEqual(res["preflight_labels"]["created"], ["type:research"])
        first_create_label = next(i for i, c in enumerate(call_log) if c[:2] == ["label", "create"] and c[2] == "type:research")
        first_issue_create = next(i for i, c in enumerate(call_log) if c[:2] == ["issue", "create"])
        self.assertLess(first_create_label, first_issue_create)

        # 2. preflight_labels=True, auto_create_labels=False raises ValueError with ZERO issue create calls
        call_log.clear()
        with self.assertRaises(ValueError) as ctx:
            gh_board.apply_wave_plan(
                plan,
                repo="acme/demo",
                dry_run=False,
                preflight_labels=True,
                auto_create_labels=False,
                runner=fake_run,
                gql=fake_gql,
            )
        self.assertIn("type:research", str(ctx.exception))
        self.assertFalse(any(c[:2] == ["issue", "create"] for c in call_log))

        # 3. Default preflight_labels=None with custom runner skips label list (legacy mock compat)
        def legacy_runner(args: list[str], stdin_text: str | None = None) -> str:
            if args[:2] == ["label", "list"]:
                raise AssertionError("Legacy runner should not receive label list by default")
            return fake_run(args, stdin_text=stdin_text)

        res_legacy = gh_board.apply_wave_plan(
            plan,
            repo="acme/demo",
            dry_run=False,
            runner=legacy_runner,
            gql=fake_gql,
        )
        self.assertTrue(res_legacy["preflight_labels"].get("skipped"))


if __name__ == "__main__":
    unittest.main()
