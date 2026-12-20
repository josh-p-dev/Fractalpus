"""Tests for CUL config, CLI dispatch, safety hook rails, org_vitals, and skill hygiene.

Uses unittest.TestCase so it runs cleanly under both `python -m pytest` and
`python -m unittest`. Isolates HOME / USERPROFILE / XDG_CONFIG_HOME /
FRACTALPUS_USER_CONFIG in every test so developer-machine state never pollutes
assertions.
"""
from __future__ import annotations

import functools
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
HOOKS_DIR = REPO_ROOT / "hooks"
CLI_SCRIPT = SCRIPTS_DIR / "fractalpus_cli.py"
CONFIG_PATH = REPO_ROOT / "fractalpus.config.json"
SCHEMA_PATH = REPO_ROOT / "fractalpus.config.schema.json"
CUL_SKILL_PATH = REPO_ROOT / "skills" / "cul" / "SKILL.md"

for _p in (str(REPO_ROOT), str(SCRIPTS_DIR), str(HOOKS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import guard_universal_safety  # noqa: E402
import org_vitals  # noqa: E402

_MACHINE_LOCAL_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\Users\\|/Users/|/home/)",
    re.IGNORECASE,
)


def _make_isolated_env(
    home_dir: Path,
    *,
    user_config: Path | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    env = dict(os.environ)
    env["HOME"] = str(home_dir)
    env["USERPROFILE"] = str(home_dir)
    env["XDG_CONFIG_HOME"] = str(home_dir / ".config")
    env["FRACTALPUS_USER_CONFIG"] = str(user_config or (home_dir / ".fractalpus" / "config.json"))
    env.pop("JEV_API_KEY", None)
    if extra:
        env.update(extra)
    return env


def _write_json(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _write_jsonl(path: Path, items: list[dict | str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        item if isinstance(item, str) else json.dumps(item)
        for item in items
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _read_jsonl(path: Path) -> list[dict]:
    records: list[dict] = []
    if not path.is_file():
        return records
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        records.append(json.loads(stripped))
    return records


def _parse_frontmatter(text: str) -> dict[str, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    meta: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return meta
        if ":" in line:
            key, val = line.split(":", 1)
            meta[key.strip()] = val.strip().strip("\"'")
    return {}


@functools.lru_cache(maxsize=1)
def _has_cul_subcommand() -> bool:
    if not CLI_SCRIPT.is_file():
        return False
    proc = subprocess.run(
        [sys.executable, str(CLI_SCRIPT), "cul", "--help"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    return proc.returncode == 0


def _create_mock_cul_cli(bin_dir: Path, *, marker_file: Path | None = None) -> Path:
    """Create a cross-platform mock CUL_CLI_BIN executable wrapper."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    py_script = bin_dir / "mock_cul_cli.py"
    marker_repr = repr(str(marker_file)) if marker_file is not None else "None"
    py_script.write_text(
        f"""#!/usr/bin/env python3
import json
import sys
from pathlib import Path

_MARKER = {marker_repr}
if _MARKER is not None:
    Path(_MARKER).write_text("invoked\\n", encoding="utf-8")

args = sys.argv[1:]
subcmd = args[0] if args else ""

if subcmd == "operator":
    payload = {{
        "ok": True,
        "command": "operator",
        "owned_window_demo": "--owned-window-demo" in args,
        "task_success": True,
        "action_latency_ms": 12.5,
        "dirty_rect_hit": True,
        "preempted": False,
        "abstained": False,
    }}
elif subcmd == "topology":
    payload = {{
        "ok": True,
        "command": "topology",
        "windows": [{{"hwnd": "owned-demo", "title": "Mock Owned Demo"}}],
        "task_success": True,
        "action_latency_ms": 4.0,
        "dirty_rect_hit": False,
        "preempted": False,
        "abstained": False,
    }}
elif subcmd == "capture":
    payload = {{
        "ok": True,
        "command": "capture",
        "task_success": True,
        "action_latency_ms": 7.5,
        "dirty_rect_hit": True,
        "preempted": False,
        "abstained": False,
    }}
elif subcmd == "probe":
    payload = {{
        "ok": True,
        "command": "probe",
        "task_success": True,
        "action_latency_ms": 5.0,
        "dirty_rect_hit": False,
        "preempted": False,
        "abstained": False,
    }}
elif subcmd == "status":
    payload = {{"ok": True, "command": "status", "available": True}}
else:
    payload = {{"ok": False, "command": subcmd, "error": "unknown_command", "args": args}}
    print(json.dumps(payload))
    sys.exit(1)

print(json.dumps(payload))
""",
        encoding="utf-8",
    )

    if os.name == "nt":
        wrapper = bin_dir / "mock_cul_cli.cmd"
        wrapper.write_text(
            f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n',
            encoding="utf-8",
        )
        return wrapper

    mode = py_script.stat().st_mode
    py_script.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return py_script


class _SandboxTestCase(unittest.TestCase):
    def _setup_sandbox(self) -> tuple[Path, Path]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        home_dir = root / "home"
        repo_dir = root / "user_repo"
        home_dir.mkdir(parents=True, exist_ok=True)
        repo_dir.mkdir(parents=True, exist_ok=True)
        return home_dir, repo_dir


class TestCulConfigAndSchema(unittest.TestCase):
    def test_config_and_schema_cul_block(self) -> None:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if "cul" not in cfg:
            self.skipTest("waiting for l2_mega_b3b cul config block")

        cul = cfg["cul"]
        self.assertIsInstance(cul, dict)
        self.assertIs(cul.get("enabled"), False)
        for key in (
            "enabled",
            "kill_switch_path",
            "max_lease_ttl_sec",
            "allowed_tiers",
            "hwnd_allowlist",
            "process_allowlist",
            "outcomes_log_path",
        ):
            self.assertIn(key, cul, msg=f"missing cul.{key} in fractalpus.config.json")

        self.assertIsInstance(cul["kill_switch_path"], str)
        self.assertTrue(cul["kill_switch_path"].strip())
        self.assertIsInstance(cul["max_lease_ttl_sec"], (int, float))
        self.assertNotIsInstance(cul["max_lease_ttl_sec"], bool)
        self.assertGreater(cul["max_lease_ttl_sec"], 0)
        self.assertIsInstance(cul["allowed_tiers"], list)
        self.assertIsInstance(cul["hwnd_allowlist"], list)
        self.assertIsInstance(cul["process_allowlist"], list)
        self.assertIsInstance(cul["outcomes_log_path"], str)
        self.assertTrue(cul["outcomes_log_path"].strip())

        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        props = schema.get("properties", {})
        self.assertIn("cul", props, msg="missing properties.cul in fractalpus.config.schema.json")
        cul_schema = props["cul"]
        self.assertEqual(cul_schema.get("type"), "object")
        cul_props = cul_schema.get("properties", {})

        expected_types = {
            "enabled": "boolean",
            "kill_switch_path": "string",
            "allowed_tiers": "array",
            "hwnd_allowlist": "array",
            "process_allowlist": "array",
            "outcomes_log_path": "string",
        }
        for key, expected_type in expected_types.items():
            self.assertIn(key, cul_props, msg=f"missing schema cul.properties.{key}")
            self.assertEqual(cul_props[key].get("type"), expected_type)

        self.assertIn("max_lease_ttl_sec", cul_props)
        ttl_schema = cul_props["max_lease_ttl_sec"]
        self.assertIn(ttl_schema.get("type"), ("integer", "number"))
        self.assertTrue(
            "minimum" in ttl_schema or "exclusiveMinimum" in ttl_schema,
            msg="max_lease_ttl_sec schema should declare a lower bound",
        )


class TestCulCliDispatch(_SandboxTestCase):
    def setUp(self) -> None:
        if not _has_cul_subcommand():
            self.skipTest("waiting for l2_mega_b3b cul CLI subcommand")

    def _run_cli(
        self,
        repo_dir: Path,
        home_dir: Path,
        args: list[str],
        *,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "cul":
            cmd = [sys.executable, str(CLI_SCRIPT), "cul", "--repo-root", str(repo_dir), *args[1:]]
        else:
            cmd = [sys.executable, str(CLI_SCRIPT), *args]
        return subprocess.run(
            cmd,
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            env=_make_isolated_env(home_dir, extra=extra_env),
        )

    def test_kill_switch_engage_status_clear(self) -> None:
        home_dir, repo_dir = self._setup_sandbox()
        _write_json(repo_dir / ".ops" / "fractalpus.json", {"cul": {"enabled": False}})
        sentinel = repo_dir / ".ops" / "cul_kill_switch"

        st0 = self._run_cli(repo_dir, home_dir, ["cul", "kill-switch", "status", "--json"])
        self.assertEqual(st0.returncode, 0, msg=f"stderr={st0.stderr}\nstdout={st0.stdout}")
        data0 = json.loads(st0.stdout)
        self.assertIsInstance(data0, dict)
        self.assertFalse(sentinel.exists())

        eng = self._run_cli(repo_dir, home_dir, ["cul", "kill-switch", "engage", "--json"])
        self.assertEqual(eng.returncode, 0, msg=f"stderr={eng.stderr}\nstdout={eng.stdout}")
        eng_data = json.loads(eng.stdout)
        self.assertIsInstance(eng_data, dict)
        self.assertTrue(sentinel.exists())

        st1 = self._run_cli(repo_dir, home_dir, ["cul", "kill-switch", "status", "--json"])
        self.assertEqual(st1.returncode, 0, msg=f"stderr={st1.stderr}\nstdout={st1.stdout}")
        data1 = json.loads(st1.stdout)
        self.assertIsInstance(data1, dict)
        self.assertTrue(data1.get("engaged") or data1.get("active") or data1.get("kill_switch_engaged"))

        clr = self._run_cli(repo_dir, home_dir, ["cul", "kill-switch", "clear", "--json"])
        self.assertEqual(clr.returncode, 0, msg=f"stderr={clr.stderr}\nstdout={clr.stdout}")
        clr_data = json.loads(clr.stdout)
        self.assertIsInstance(clr_data, dict)
        self.assertFalse(sentinel.exists())

    def test_auth_json_reports_effective_policy(self) -> None:
        home_dir, repo_dir = self._setup_sandbox()
        _write_json(
            repo_dir / ".ops" / "fractalpus.json",
            {
                "cul": {
                    "enabled": False,
                    "kill_switch_path": ".ops/cul_kill_switch",
                    "max_lease_ttl_sec": 30,
                    "allowed_tiers": ["L3"],
                    "hwnd_allowlist": ["owned-demo"],
                    "process_allowlist": ["notepad.exe"],
                    "outcomes_log_path": ".ops/cul_outcomes.jsonl",
                }
            },
        )
        proc = self._run_cli(repo_dir, home_dir, ["cul", "auth", "--json"])
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        data = json.loads(proc.stdout)
        self.assertIsInstance(data, dict)
        for key in (
            "enabled",
            "kill_switch_path",
            "max_lease_ttl_sec",
            "allowed_tiers",
            "hwnd_allowlist",
            "process_allowlist",
        ):
            self.assertIn(key, data, msg=f"missing policy field {key} in cul auth --json: {data}")

    def test_operator_blocked_fail_closed_when_kill_switch_engaged(self) -> None:
        home_dir, repo_dir = self._setup_sandbox()
        _write_json(repo_dir / ".ops" / "fractalpus.json", {"cul": {"enabled": False}})
        sentinel = repo_dir / ".ops" / "cul_kill_switch"
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel.write_text("engaged\n", encoding="utf-8")

        mock_bin = _create_mock_cul_cli(home_dir / "bin")
        proc = self._run_cli(
            repo_dir,
            home_dir,
            ["cul", "operator", "--owned-window-demo", "--json"],
            extra_env={"CUL_CLI_BIN": str(mock_bin)},
        )
        self.assertEqual(proc.returncode, 2, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        data = json.loads(proc.stdout)
        self.assertIs(data.get("abstained"), True)
        self.assertEqual(data.get("reason"), "kill_switch_engaged")

        outcomes = _read_jsonl(repo_dir / ".ops" / "cul_outcomes.jsonl")
        self.assertGreaterEqual(len(outcomes), 1)
        last = outcomes[-1]
        self.assertIs(last.get("abstained"), True)
        self.assertEqual(last.get("reason"), "kill_switch_engaged")

    def test_mock_cul_cli_operator_topology_and_replay(self) -> None:
        home_dir, repo_dir = self._setup_sandbox()
        _write_json(repo_dir / ".ops" / "fractalpus.json", {"cul": {"enabled": True}})
        mock_bin = _create_mock_cul_cli(home_dir / "bin")
        env_extra = {"CUL_CLI_BIN": str(mock_bin)}

        op_proc = self._run_cli(
            repo_dir,
            home_dir,
            ["cul", "operator", "--owned-window-demo", "--json"],
            extra_env=env_extra,
        )
        self.assertEqual(op_proc.returncode, 0, msg=f"stderr={op_proc.stderr}\nstdout={op_proc.stdout}")
        op_data = json.loads(op_proc.stdout)
        self.assertIs(op_data.get("ok"), True)
        self.assertEqual(op_data.get("command"), "operator")
        self.assertIs(op_data.get("owned_window_demo"), True)

        topo_proc = self._run_cli(
            repo_dir,
            home_dir,
            ["cul", "topology", "--json"],
            extra_env=env_extra,
        )
        self.assertEqual(topo_proc.returncode, 0, msg=f"stderr={topo_proc.stderr}\nstdout={topo_proc.stdout}")
        topo_data = json.loads(topo_proc.stdout)
        self.assertIs(topo_data.get("ok"), True)
        self.assertEqual(topo_data.get("command"), "topology")

        outcomes_path = repo_dir / ".ops" / "cul_outcomes.jsonl"
        outcomes = _read_jsonl(outcomes_path)
        self.assertEqual(len(outcomes), 2, msg=f"expected 2 receipts, got {outcomes}")

        replay_proc = self._run_cli(
            repo_dir,
            home_dir,
            ["cul", "replay", "--json"],
            extra_env=env_extra,
        )
        self.assertEqual(replay_proc.returncode, 0, msg=f"stderr={replay_proc.stderr}\nstdout={replay_proc.stdout}")
        replay_data = json.loads(replay_proc.stdout)
        self.assertIsInstance(replay_data, dict)
        self.assertIs(replay_data.get("ok"), True)
        summary = replay_data.get("summary", {})
        self.assertEqual(summary.get("count"), 2)
        self.assertEqual(summary.get("success_count"), 2)
        self.assertAlmostEqual(summary.get("success_rate"), 1.0)
        self.assertAlmostEqual(summary.get("p50_latency_ms"), 8.25)
        self.assertAlmostEqual(summary.get("dirty_rect_hit_rate"), 0.5)
        self.assertEqual(summary.get("preemptions"), 0)
        self.assertEqual(summary.get("abstentions"), 0)
        self.assertAlmostEqual(summary.get("abstention_rate"), 0.0)
        self.assertEqual(summary.get("malformed_lines"), 0)
        self.assertEqual(len(replay_data.get("entries", [])), 2)

    def test_disabled_policy_abstains_before_subprocess_and_keeps_inspect_commands(self) -> None:
        home_dir, repo_dir = self._setup_sandbox()
        _write_json(repo_dir / ".ops" / "fractalpus.json", {"cul": {"enabled": False}})
        marker = home_dir / "invoked.marker"
        mock_bin = _create_mock_cul_cli(home_dir / "bin", marker_file=marker)
        env_extra = {"CUL_CLI_BIN": str(mock_bin)}

        for cmd_args in (
            ["cul", "capture", "--hwnd", "owned-demo", "--json"],
            ["cul", "operator", "--owned-window-demo", "--json"],
            ["cul", "probe", "--text", "ok", "--json"],
            ["cul", "topology", "--json"],
        ):
            with self.subTest(cmd=cmd_args):
                proc = self._run_cli(repo_dir, home_dir, cmd_args, extra_env=env_extra)
                self.assertEqual(proc.returncode, 2, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
                data = json.loads(proc.stdout)
                self.assertIs(data.get("ok"), False)
                self.assertIs(data.get("abstained"), True)
                self.assertEqual(data.get("reason"), "cul_disabled")
                self.assertFalse(marker.exists(), msg=f"subprocess must not be invoked for {cmd_args}")

        # Inspection commands remain readable when enabled: false.
        auth_proc = self._run_cli(repo_dir, home_dir, ["cul", "auth", "--json"], extra_env=env_extra)
        self.assertEqual(auth_proc.returncode, 0, msg=f"stderr={auth_proc.stderr}\nstdout={auth_proc.stdout}")
        replay_proc = self._run_cli(repo_dir, home_dir, ["cul", "replay", "--json"], extra_env=env_extra)
        self.assertEqual(replay_proc.returncode, 0, msg=f"stderr={replay_proc.stderr}\nstdout={replay_proc.stdout}")
        status_proc = self._run_cli(repo_dir, home_dir, ["cul", "status", "--json"], extra_env=env_extra)
        self.assertEqual(status_proc.returncode, 0, msg=f"stderr={status_proc.stderr}\nstdout={status_proc.stdout}")

    def test_non_allowlisted_hwnd_and_disallowed_tier_abstain_before_dispatch(self) -> None:
        home_dir, repo_dir = self._setup_sandbox()
        _write_json(
            repo_dir / ".ops" / "fractalpus.json",
            {
                "cul": {
                    "enabled": True,
                    "allowed_tiers": ["L3"],
                    "hwnd_allowlist": ["0x3039"],
                }
            },
        )
        marker = home_dir / "invoked.marker"
        mock_bin = _create_mock_cul_cli(home_dir / "bin", marker_file=marker)

        # Disallowed caller tier
        tier_proc = self._run_cli(
            repo_dir,
            home_dir,
            ["cul", "capture", "--hwnd", "owned-demo", "--json"],
            extra_env={"CUL_CLI_BIN": str(mock_bin), "FRACTALPUS_LEVEL": "L1"},
        )
        self.assertEqual(tier_proc.returncode, 2, msg=f"stderr={tier_proc.stderr}\nstdout={tier_proc.stdout}")
        self.assertEqual(json.loads(tier_proc.stdout).get("reason"), "tier_not_allowed")
        self.assertFalse(marker.exists())

        # Non-allowlisted numeric hwnd
        hwnd_proc = self._run_cli(
            repo_dir,
            home_dir,
            ["cul", "capture", "--hwnd", "99999", "--json"],
            extra_env={"CUL_CLI_BIN": str(mock_bin), "FRACTALPUS_LEVEL": "L3"},
        )
        self.assertEqual(hwnd_proc.returncode, 2, msg=f"stderr={hwnd_proc.stderr}\nstdout={hwnd_proc.stdout}")
        self.assertEqual(json.loads(hwnd_proc.stdout).get("reason"), "target_not_allowlisted")
        self.assertFalse(marker.exists())

        # Untargeted operator without --owned-window-demo or --hwnd
        op_proc = self._run_cli(
            repo_dir,
            home_dir,
            ["cul", "operator", "--json"],
            extra_env={"CUL_CLI_BIN": str(mock_bin), "FRACTALPUS_LEVEL": "L3"},
        )
        self.assertEqual(op_proc.returncode, 2, msg=f"stderr={op_proc.stderr}\nstdout={op_proc.stdout}")
        self.assertEqual(json.loads(op_proc.stdout).get("reason"), "target_not_allowlisted")
        self.assertFalse(marker.exists())

        # Allowlisted numeric hwnd (12345 == 0x3039) with allowed tier L3 succeeds
        ok_proc = self._run_cli(
            repo_dir,
            home_dir,
            ["cul", "capture", "--hwnd", "12345", "--json"],
            extra_env={"CUL_CLI_BIN": str(mock_bin), "FRACTALPUS_LEVEL": "L3"},
        )
        self.assertEqual(ok_proc.returncode, 0, msg=f"stderr={ok_proc.stderr}\nstdout={ok_proc.stdout}")
        self.assertIs(json.loads(ok_proc.stdout).get("ok"), True)
        self.assertTrue(marker.exists())

    def test_kill_switch_gates_probe_and_topology_via_sentinel_and_env(self) -> None:
        home_dir, repo_dir = self._setup_sandbox()
        _write_json(repo_dir / ".ops" / "fractalpus.json", {"cul": {"enabled": True}})
        marker = home_dir / "invoked.marker"
        mock_bin = _create_mock_cul_cli(home_dir / "bin", marker_file=marker)

        # Sentinel file blocks both probe and topology
        sentinel = repo_dir / ".ops" / "cul_kill_switch"
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel.write_text("engaged\n", encoding="utf-8")

        for cmd_args in (["cul", "probe", "--text", "hi", "--json"], ["cul", "topology", "--json"]):
            proc = self._run_cli(
                repo_dir,
                home_dir,
                cmd_args,
                extra_env={"CUL_CLI_BIN": str(mock_bin)},
            )
            self.assertEqual(proc.returncode, 2, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
            data = json.loads(proc.stdout)
            self.assertIs(data.get("abstained"), True)
            self.assertEqual(data.get("reason"), "kill_switch_engaged")
            self.assertFalse(marker.exists())

        # Remove sentinel; env var FRACTALPUS_CUL_KILL_SWITCH=1 still blocks both
        sentinel.unlink()
        for cmd_args in (["cul", "probe", "--text", "hi", "--json"], ["cul", "topology", "--json"]):
            proc = self._run_cli(
                repo_dir,
                home_dir,
                cmd_args,
                extra_env={"CUL_CLI_BIN": str(mock_bin), "FRACTALPUS_CUL_KILL_SWITCH": "1"},
            )
            self.assertEqual(proc.returncode, 2, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
            data = json.loads(proc.stdout)
            self.assertIs(data.get("abstained"), True)
            self.assertEqual(data.get("reason"), "kill_switch_engaged")
            self.assertFalse(marker.exists())

    def test_auth_discovers_repo_root_kill_switch_from_nested_subdir(self) -> None:
        home_dir, repo_dir = self._setup_sandbox()
        _write_json(repo_dir / ".ops" / "fractalpus.json", {"cul": {"enabled": False}})
        sentinel = repo_dir / ".ops" / "cul_kill_switch"
        sentinel.write_text("engaged\n", encoding="utf-8")
        nested = repo_dir / "nested" / "deep"
        nested.mkdir(parents=True, exist_ok=True)

        proc = subprocess.run(
            [sys.executable, str(CLI_SCRIPT), "cul", "auth", "--json"],
            cwd=str(nested),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            env=_make_isolated_env(home_dir),
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        data = json.loads(proc.stdout)
        self.assertIs(data.get("kill_switch_engaged"), True, msg=f"expected engaged from repo root, got {data}")
        self.assertEqual(Path(data["kill_switch_path"]).resolve(), sentinel.resolve())


class TestGuardUniversalSafetyCulRails(_SandboxTestCase):
    def test_blocks_raw_os_input_injection(self) -> None:
        _home, repo_dir = self._setup_sandbox()
        blocked = [
            'python -c "import ctypes; ctypes.windll.user32.SendInput(1, None, 0)"',
            'powershell -Command "Add-Type -MemberDefinition SendInput"',
            'python -c "user32.SendInput()"',
            'python -c "mouse_event(2, 0, 0, 0, 0)"',
            'python -c "keybd_event(0x41, 0, 0, 0)"',
        ]
        for cmd in blocked:
            with self.subTest(cmd=cmd):
                res = guard_universal_safety.evaluate_command(cmd, cwd=str(repo_dir))
                self.assertEqual(res.get("decision"), "deny", msg=f"expected deny for {cmd!r}, got {res}")

    def test_allows_safe_dev_search_test_and_selftest_commands(self) -> None:
        _home, repo_dir = self._setup_sandbox()
        allowed = [
            "pytest -k SendInput",
            "python -m pytest -k mouse_event",
            "cargo test",
            "cargo build",
            "rg SendInput",
            "git grep SendInput",
            "grep SendInput hooks/guard_universal_safety.py",
            "Select-String SendInput hooks/guard_universal_safety.py",
            "python -B hooks/guard_universal_safety.py --self-test",
        ]
        for cmd in allowed:
            with self.subTest(cmd=cmd):
                res = guard_universal_safety.evaluate_command(cmd, cwd=str(repo_dir))
                self.assertEqual(res.get("decision"), "allow", msg=f"expected allow for {cmd!r}, got {res}")

    def test_blocks_direct_unguarded_cul_cli_operator_and_allows_demo(self) -> None:
        _home, repo_dir = self._setup_sandbox()
        res_deny = guard_universal_safety.evaluate_command("cul_cli operator --json", cwd=str(repo_dir))
        self.assertEqual(res_deny.get("decision"), "deny", msg=str(res_deny))

        res_allow = guard_universal_safety.evaluate_command(
            "cul_cli operator --owned-window-demo --json", cwd=str(repo_dir)
        )
        self.assertEqual(res_allow.get("decision"), "allow", msg=str(res_allow))

    def test_kill_switch_default_sentinel_blocks_mutating_and_allows_inspection(self) -> None:
        _home, repo_dir = self._setup_sandbox()
        sentinel = repo_dir / ".ops" / "cul_kill_switch"
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel.write_text("engaged\n", encoding="utf-8")

        blocked = [
            "fractalpus cul operator --owned-window-demo --json",
            "fractalpus cul capture --hwnd owned-demo --json",
            "python -B scripts/fractalpus_cli.py cul operator --owned-window-demo --json",
            "python -B scripts/fractalpus_cli.py cul capture --hwnd owned-demo --json",
            "cul_cli operator --owned-window-demo --json",
            "cul_cli capture --hwnd owned-demo --json",
        ]
        for cmd in blocked:
            with self.subTest(blocked=cmd):
                res = guard_universal_safety.evaluate_command(cmd, cwd=str(repo_dir))
                self.assertEqual(res.get("decision"), "deny", msg=f"expected deny for {cmd!r}, got {res}")

        allowed = [
            "fractalpus cul status --json",
            "fractalpus cul kill-switch status --json",
            "fractalpus cul kill-switch clear --json",
            "cul_cli status --json",
        ]
        for cmd in allowed:
            with self.subTest(allowed=cmd):
                res = guard_universal_safety.evaluate_command(cmd, cwd=str(repo_dir))
                self.assertEqual(res.get("decision"), "allow", msg=f"expected allow for {cmd!r}, got {res}")

    def test_kill_switch_explicit_path_flag(self) -> None:
        _home, repo_dir = self._setup_sandbox()
        custom_ks = repo_dir / "custom" / "ks.flag"
        custom_ks.parent.mkdir(parents=True, exist_ok=True)
        custom_ks.write_text("engaged\n", encoding="utf-8")
        absent_ks = repo_dir / "custom" / "absent.flag"

        for cmd in (
            f'fractalpus cul operator --kill-switch-path "{custom_ks}" --json',
            f'cul_cli operator --owned-window-demo --kill-switch-path={custom_ks}',
        ):
            with self.subTest(blocked=cmd):
                res = guard_universal_safety.evaluate_command(cmd, cwd=str(repo_dir))
                self.assertEqual(res.get("decision"), "deny", msg=f"expected deny for {cmd!r}, got {res}")

        for cmd in (
            f'fractalpus cul operator --kill-switch-path "{absent_ks}" --json',
            f'cul_cli operator --owned-window-demo --kill-switch-path={absent_ks}',
        ):
            with self.subTest(allowed=cmd):
                res = guard_universal_safety.evaluate_command(cmd, cwd=str(repo_dir))
                self.assertEqual(res.get("decision"), "allow", msg=f"expected allow for {cmd!r}, got {res}")


class TestOrgVitalsCulMetrics(_SandboxTestCase):
    def _run_vitals(self, home_dir: Path, repo_dir: Path) -> dict:
        with mock.patch.dict(os.environ, _make_isolated_env(home_dir), clear=True):
            return org_vitals.run_vitals(repo_root=repo_dir, fast_local_only=True)

    def test_disabled_without_outcomes_emits_zero_false_alarms(self) -> None:
        home_dir, repo_dir = self._setup_sandbox()
        _write_json(
            repo_dir / ".ops" / "fractalpus.json",
            {
                "gear_state": {"active_gear": "cruise"},
                "cul": {"enabled": False},
            },
        )
        rep = self._run_vitals(home_dir, repo_dir)
        self.assertEqual(rep.get("cul_outcomes_count"), 0)
        self.assertIsNone(rep.get("cul_task_success_rate"))
        self.assertIsNone(rep.get("cul_action_latency_ms_p50"))
        self.assertIsNone(rep.get("cul_dirty_rect_hit_rate"))
        self.assertEqual(rep.get("cul_preemption_count"), 0)
        self.assertIsNone(rep.get("cul_abstention_rate"))
        self.assertEqual(rep.get("cul", {}).get("status"), "disabled")

        dormant_or_cul_alarms = [
            a
            for a in rep.get("alarms", [])
            if "CUL" in str(a.get("code", "")).upper()
            or a.get("code") == "SUBSYSTEM_DORMANT"
        ]
        self.assertEqual(dormant_or_cul_alarms, [], msg=f"unexpected alarms: {dormant_or_cul_alarms}")

    def test_enabled_without_outcomes_is_no_opportunity_with_zero_alarms(self) -> None:
        home_dir, repo_dir = self._setup_sandbox()
        _write_json(
            repo_dir / ".ops" / "fractalpus.json",
            {
                "gear_state": {"active_gear": "cruise"},
                "cul": {"enabled": True},
            },
        )
        rep = self._run_vitals(home_dir, repo_dir)
        self.assertEqual(rep.get("cul", {}).get("status"), "no_opportunity")
        self.assertEqual(rep.get("cul_outcomes_count"), 0)
        cul_alarms = [a for a in rep.get("alarms", []) if "CUL" in str(a.get("code", "")).upper()]
        self.assertEqual(cul_alarms, [])

    def test_parses_outcomes_odd_median_malformed_and_bool_latency(self) -> None:
        home_dir, repo_dir = self._setup_sandbox()
        _write_json(
            repo_dir / ".ops" / "fractalpus.json",
            {
                "gear_state": {"active_gear": "cruise"},
                "cul": {"enabled": True},
            },
        )
        _write_jsonl(
            repo_dir / ".ops" / "cul_outcomes.jsonl",
            [
                "{not valid json",
                "[]",
                {
                    "task_success": True,
                    "action_latency_ms": 10.0,
                    "dirty_rect_hit": True,
                    "preempted": False,
                    "abstained": False,
                },
                {
                    "task_success": False,
                    "action_latency_ms": True,  # bool must be ignored for latency median
                    "dirty_rect_hit": False,
                    "preempted": True,
                    "abstained": False,
                },
                {
                    "task_success": True,
                    "action_latency_ms": 30.0,
                    "dirty_rect_hit": True,
                    "preempted": False,
                    "abstained": False,
                },
                {
                    "task_success": False,
                    "action_latency_ms": 20.0,
                    "dirty_rect_hit": False,
                    "preempted": False,
                    "abstained": True,
                },
                {
                    "task_success": True,
                    "action_latency_ms": "bad",
                    "dirty_rect_hit": True,
                    "preempted": True,
                    "abstained": False,
                },
            ],
        )
        rep = self._run_vitals(home_dir, repo_dir)
        self.assertEqual(rep.get("cul_outcomes_count"), 5)
        self.assertAlmostEqual(rep.get("cul_task_success_rate"), round(3 / 5, 4))
        # Valid latencies: [10.0, 20.0, 30.0] -> odd median = 20.0
        self.assertAlmostEqual(rep.get("cul_action_latency_ms_p50"), 20.0)
        self.assertAlmostEqual(rep.get("cul_dirty_rect_hit_rate"), round(3 / 5, 4))
        self.assertEqual(rep.get("cul_preemption_count"), 2)
        self.assertAlmostEqual(rep.get("cul_abstention_rate"), round(1 / 5, 4))
        self.assertEqual(rep.get("cul", {}).get("status"), "ok")

    def test_even_median_and_custom_outcomes_log_path(self) -> None:
        home_dir, repo_dir = self._setup_sandbox()
        custom_rel = "telemetry/custom_cul.jsonl"
        _write_json(
            repo_dir / ".ops" / "fractalpus.json",
            {
                "gear_state": {"active_gear": "cruise"},
                "cul": {
                    "enabled": True,
                    "outcomes_log_path": custom_rel,
                },
            },
        )
        _write_jsonl(
            repo_dir / custom_rel,
            [
                {"task_success": True, "action_latency_ms": 10.0, "dirty_rect_hit": True, "preempted": False, "abstained": False},
                {"task_success": True, "action_latency_ms": 20.0, "dirty_rect_hit": False, "preempted": False, "abstained": False},
                {"task_success": False, "action_latency_ms": 40.0, "dirty_rect_hit": True, "preempted": False, "abstained": True},
                {"task_success": False, "action_latency_ms": 50.0, "dirty_rect_hit": False, "preempted": True, "abstained": False},
            ],
        )
        rep = self._run_vitals(home_dir, repo_dir)
        self.assertEqual(rep.get("cul_outcomes_count"), 4)
        # Valid latencies: [10.0, 20.0, 40.0, 50.0] -> even median = (20+40)/2 = 30.0
        self.assertAlmostEqual(rep.get("cul_action_latency_ms_p50"), 30.0)
        self.assertAlmostEqual(rep.get("cul_task_success_rate"), 0.5)
        self.assertAlmostEqual(rep.get("cul_dirty_rect_hit_rate"), 0.5)
        self.assertEqual(rep.get("cul_preemption_count"), 1)
        self.assertAlmostEqual(rep.get("cul_abstention_rate"), 0.25)
        self.assertEqual(rep.get("cul", {}).get("outcomes_log_path"), custom_rel)


class TestCulSkillHygiene(unittest.TestCase):
    def test_skill_frontmatter_and_no_machine_local_paths(self) -> None:
        if not CUL_SKILL_PATH.is_file():
            self.skipTest("waiting for l2_mega_b3b skills/cul/SKILL.md")

        text = CUL_SKILL_PATH.read_text(encoding="utf-8")
        meta = _parse_frontmatter(text)
        self.assertEqual(meta.get("name"), "cul", msg=f"bad SKILL.md frontmatter: {meta}")
        self.assertTrue(meta.get("description", "").strip(), msg="missing description in SKILL.md frontmatter")
        self.assertIsNone(
            _MACHINE_LOCAL_PATH_RE.search(text),
            msg="skills/cul/SKILL.md must not contain machine-local paths",
        )


if __name__ == "__main__":
    unittest.main()
