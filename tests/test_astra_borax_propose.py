"""Offline unittest suite for Astra Borax Hunt & Challenger Tournament in scripts/rsi_propose.py.

Covers Epic #258 / Issue #259 contracts and kills mutants:
- M259-1: Worktree leak on exception in cand-2
- M259-2: shutil.rmtree / rm -rf forbidden + dirty repo files preserved
- M259-3: Fail-open --astra-borax-hunt across all 5 failure modes
- Winner selection & deterministic tie-break
- CLI validation & invoke_astra_portable.py trust boundary
- Backward compatibility when flags are omitted

100% offline, pure stdlib unittest, cross-OS (sys.executable + temp .py stubs).
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
RSI_PROPOSE_PATH = REPO_ROOT / "scripts" / "rsi_propose.py"

EXPECTED_TOURNAMENT_KEYS = frozenset({
    "enabled",
    "mode",
    "model",
    "effort",
    "k",
    "base_sha",
    "oracle_cmd",
    "candidates",
    "winner_id",
    "verdict",
    "leaked_worktrees",
    "leaked_refs",
})

EXPECTED_CANDIDATE_KEYS = frozenset({
    "id",
    "worktree",
    "challenger_exit",
    "oracle_exit",
    "diff_lines",
    "elapsed_s",
    "eligible",
    "severity_counts",
    "error",
})


def _load_rsi_propose() -> Any:
    helper_path = REPO_ROOT / "scripts" / "_sibling_loader.py"
    helper_mod = sys.modules.get("_sibling_loader")
    if helper_mod is None:
        helper_spec = importlib.util.spec_from_file_location("_sibling_loader", helper_path)
        assert helper_spec is not None and helper_spec.loader is not None
        helper_mod = importlib.util.module_from_spec(helper_spec)
        sys.modules["_sibling_loader"] = helper_mod
        helper_spec.loader.exec_module(helper_mod)
    return helper_mod.load_sibling_module("rsi_propose", cache_name="rsi_propose_borax_test")


def _cmd_str(exe: str | Path, script: str | Path, *extra: str) -> str:
    """Build a cross-OS command string safe for shlex.split on Windows paths with spaces."""
    parts = [Path(exe).as_posix(), Path(script).as_posix(), *extra]
    return subprocess.list2cmdline(parts)


def _git(repo_root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=check,
    )


def _worktree_list(repo_root: Path) -> str:
    return _git(repo_root, "worktree", "list", "--porcelain").stdout.strip()


def _refs_list(repo_root: Path) -> str:
    return _git(repo_root, "for-each-ref").stdout.strip()


def _make_stub_script(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text(body, encoding="utf-8")
    return path


def _invoke_main(mod: Any, argv: list[str]) -> tuple[int, str, str]:
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
        try:
            rc = mod.main(argv)
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 1
    return int(rc), stdout_buf.getvalue(), stderr_buf.getvalue()


class TestAstraBoraxPropose(unittest.TestCase):
    """Unit and offline integration tests for rsi_propose.py Borax tournament."""

    def setUp(self) -> None:
        self.mod = _load_rsi_propose()
        self._tmp = tempfile.TemporaryDirectory(prefix="astra_borax_test_")
        self.tmp_root = Path(self._tmp.name)

        self.repo_root = self.tmp_root / "repo"
        self.repo_root.mkdir(parents=True, exist_ok=True)
        self.worktree_root = self.tmp_root / "wt_root"
        self.stubs_dir = self.tmp_root / "stubs"
        self.stubs_dir.mkdir(parents=True, exist_ok=True)

        # Initialize isolated git repository with an initial commit.
        _git(self.repo_root, "init")
        _git(self.repo_root, "config", "user.email", "test@example.invalid")
        _git(self.repo_root, "config", "user.name", "Test User")
        _git(self.repo_root, "config", "commit.gpgsign", "false")

        self.tracked_file = self.repo_root / "app.py"
        self.tracked_file.write_text("VALUE = 1\n", encoding="utf-8")
        _git(self.repo_root, "add", "app.py")
        _git(self.repo_root, "commit", "-m", "initial commit")

        # Minimal ops directory containing an invalid DONE.json finding.
        self.ops_dir = self.repo_root / ".ops"
        self.ops_dir.mkdir(parents=True, exist_ok=True)
        self.bad_done = self.ops_dir / "DONE.json"
        self.bad_done.write_text("{invalid json", encoding="utf-8")

        self.baseline_worktrees = _worktree_list(self.repo_root)
        self.baseline_refs = _refs_list(self.repo_root)

        self.pass_oracle = _make_stub_script(
            self.stubs_dir,
            "oracle_pass.py",
            "import sys\nsys.exit(0)\n",
        )
        self.fail_oracle = _make_stub_script(
            self.stubs_dir,
            "oracle_fail.py",
            "import sys\nsys.exit(1)\n",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _assert_zero_leaks(self) -> None:
        self.assertEqual(_worktree_list(self.repo_root), self.baseline_worktrees)
        self.assertEqual(_refs_list(self.repo_root), self.baseline_refs)
        if self.worktree_root.exists():
            leftovers = list(self.worktree_root.iterdir())
            self.assertEqual(leftovers, [], f"Leaked worktree dirs: {leftovers}")

    def _assert_receipt_schema(self, bt: dict[str, Any]) -> None:
        self.assertTrue(
            EXPECTED_TOURNAMENT_KEYS.issubset(bt.keys()),
            f"Missing tournament keys: {EXPECTED_TOURNAMENT_KEYS - set(bt.keys())}",
        )
        self.assertTrue(bt["enabled"])
        self.assertIsInstance(bt["candidates"], list)
        for cand in bt["candidates"]:
            self.assertTrue(
                EXPECTED_CANDIDATE_KEYS.issubset(cand.keys()),
                f"Missing candidate keys: {EXPECTED_CANDIDATE_KEYS - set(cand.keys())}",
            )

    def _base_cli_args(
        self,
        *,
        challenger_cmd: str,
        oracle_cmd: str,
        challenger_k: int = 2,
        timeout: float = 15.0,
        mode: str = "challenger",
        astra_borax_hunt: bool = True,
    ) -> list[str]:
        args = [
            "--ops-dir", str(self.ops_dir),
            "--repo-root", str(self.repo_root),
            "--worktree-root", str(self.worktree_root),
            "--mode", mode,
            "--challenger-k", str(challenger_k),
            "--timeout", str(timeout),
            "--challenger-cmd", challenger_cmd,
            "--oracle-cmd", oracle_cmd,
            "--json",
        ]
        if astra_borax_hunt:
            args.append("--astra-borax-hunt")
        return args

    # ------------------------------------------------------------------
    # 1. M259-1: Worktree leak on exception in cand-2
    # ------------------------------------------------------------------
    def test_m259_1_no_worktree_leak_on_exception_in_cand_2(self) -> None:
        stub = _make_stub_script(
            self.stubs_dir,
            "challenger_ok.py",
            """
import hashlib, json, os
from pathlib import Path

wt = Path(os.environ["RSI_WORKTREE"])
meta = Path(os.environ["RSI_META_JSON"])
out = Path(os.environ["RSI_OUTPUT_PATH"])
cid = os.environ["RSI_CANDIDATE_ID"]

(wt / "app.py").write_text(f"VALUE = 2\\n# {cid}\\n", encoding="utf-8")
content = f"patch for {cid}\\n".encode("utf-8")
out.write_bytes(content)
sha = hashlib.sha256(content).hexdigest()
receipt = {
    "exit_code": 0,
    "output_path": str(out),
    "output_sha256": sha,
    "severity_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0},
}
meta.write_text(json.dumps(receipt), encoding="utf-8")
print(json.dumps(receipt))
""",
        )

        report = self.mod.generate_report(ops_dir=self.ops_dir, repo=None, min_frequency=1)
        real_popen = subprocess.Popen
        cand_1_challenger_ran = False
        cand_2_fault_injected = False
        stub_name = stub.name
        stub_posix = stub.as_posix()

        def _failing_popen(*args: Any, **kwargs: Any) -> Any:
            nonlocal cand_1_challenger_ran, cand_2_fault_injected
            env = kwargs.get("env") or {}
            cid = env.get("RSI_CANDIDATE_ID")
            cmd_args = args[0] if args else kwargs.get("args", [])
            if isinstance(cmd_args, (list, tuple)):
                cmd_tokens = [str(tok) for tok in cmd_args]
            else:
                cmd_tokens = [str(cmd_args)]
            is_challenger = any(
                stub_name in tok or stub_posix in tok.replace("\\", "/")
                for tok in cmd_tokens
            )
            if is_challenger and cid == "cand-1":
                cand_1_challenger_ran = True
            elif is_challenger and cid == "cand-2":
                cand_2_fault_injected = True
                raise RuntimeError("injected failure in cand-2")
            return real_popen(*args, **kwargs)

        with mock.patch.object(subprocess, "Popen", side_effect=_failing_popen):
            try:
                bt = self.mod.run_borax_tournament(
                    report=report,
                    repo_root=self.repo_root,
                    worktree_root=self.worktree_root,
                    k=2,
                    oracle_cmd=_cmd_str(sys.executable, self.pass_oracle),
                    challenger_cmd=_cmd_str(sys.executable, stub),
                    timeout=15.0,
                    mode="challenger",
                )
            except RuntimeError:
                bt = None

        self.assertTrue(cand_1_challenger_ran, "Expected cand-1 challenger stub to run before cand-2 fault")
        self.assertTrue(cand_2_fault_injected, "Expected fault to be injected in cand-2 challenger stub")
        if bt is not None:
            self.assertEqual(bt.get("leaked_worktrees"), 0)
            self.assertEqual(bt.get("leaked_refs"), 0)
            self.assertIsNone(bt.get("winner_id"))
            self.assertEqual(bt.get("verdict"), "error")
        self._assert_zero_leaks()

    # ------------------------------------------------------------------
    # 2. M259-2: shutil.rmtree / rm -rf forbidden & dirty repo untouched
    # ------------------------------------------------------------------
    def test_m259_2_no_rmtree_no_rm_rf_and_dirty_files_untouched(self) -> None:
        source = RSI_PROPOSE_PATH.read_text(encoding="utf-8")
        self.assertNotIn("shutil.rmtree", source)
        self.assertIsNone(re.search(r"rm\s+-rf", source), "Found forbidden 'rm -rf' in rsi_propose.py")

        # Create dirty modified tracked file + untracked file in repo_root.
        dirty_tracked_content = "VALUE = 999  # dirty local edit\n"
        self.tracked_file.write_text(dirty_tracked_content, encoding="utf-8")
        untracked_file = self.repo_root / "untracked_keep.txt"
        untracked_content = "must survive tournament untouched\n"
        untracked_file.write_text(untracked_content, encoding="utf-8")

        stub = _make_stub_script(
            self.stubs_dir,
            "challenger_clean.py",
            """
import hashlib, json, os
from pathlib import Path

wt = Path(os.environ["RSI_WORKTREE"])
meta = Path(os.environ["RSI_META_JSON"])
out = Path(os.environ["RSI_OUTPUT_PATH"])
cid = os.environ["RSI_CANDIDATE_ID"]

(wt / "app.py").write_text(f"VALUE = 42\\n# {cid}\\n", encoding="utf-8")
content = f"ok {cid}\\n".encode("utf-8")
out.write_bytes(content)
receipt = {
    "exit_code": 0,
    "output_path": str(out),
    "output_sha256": hashlib.sha256(content).hexdigest(),
    "severity_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0},
}
meta.write_text(json.dumps(receipt), encoding="utf-8")
print(json.dumps(receipt))
""",
        )

        def _forbid_rmtree(*_args: Any, **_kwargs: Any) -> None:
            raise AssertionError("shutil.rmtree forbidden!")

        argv = self._base_cli_args(
            challenger_cmd=_cmd_str(sys.executable, stub),
            oracle_cmd=_cmd_str(sys.executable, self.pass_oracle),
            challenger_k=2,
        )
        with mock.patch.object(shutil, "rmtree", side_effect=_forbid_rmtree):
            rc, stdout, stderr = _invoke_main(self.mod, argv)

        self.assertEqual(rc, 0, f"Expected exit 0, got {rc}; stderr={stderr}")
        payload = json.loads(stdout)
        self._assert_receipt_schema(payload["borax_tournament"])
        self.assertEqual(payload["borax_tournament"]["verdict"], "winner")
        self.assertEqual(payload["borax_tournament"]["leaked_worktrees"], 0)
        self.assertEqual(payload["borax_tournament"]["leaked_refs"], 0)

        # Dirty tracked and untracked files in repo_root must remain intact.
        self.assertEqual(self.tracked_file.read_text(encoding="utf-8"), dirty_tracked_content)
        self.assertEqual(untracked_file.read_text(encoding="utf-8"), untracked_content)
        self._assert_zero_leaks()

    # ------------------------------------------------------------------
    # 3. M259-3: Fail-open --astra-borax-hunt across all 5 failure modes
    # ------------------------------------------------------------------
    def test_m259_3_fail_closed_all_five_failure_modes(self) -> None:
        missing_bin = self.stubs_dir / "definitely_missing_challenger_binary"
        sleep_stub = _make_stub_script(
            self.stubs_dir,
            "challenger_sleep.py",
            "import time\ntime.sleep(3.0)\n",
        )
        exit3_stub = _make_stub_script(
            self.stubs_dir,
            "challenger_exit3.py",
            "import sys\nsys.stderr.write('boom\\n')\nsys.exit(3)\n",
        )
        empty_stub = _make_stub_script(
            self.stubs_dir,
            "challenger_empty.py",
            "import sys\nsys.exit(0)\n",
        )
        bad_sha_stub = _make_stub_script(
            self.stubs_dir,
            "challenger_bad_sha.py",
            """
import json, os
from pathlib import Path

wt = Path(os.environ["RSI_WORKTREE"])
meta = Path(os.environ["RSI_META_JSON"])
out = Path(os.environ["RSI_OUTPUT_PATH"])

(wt / "app.py").write_text("VALUE = 7\\n# bad sha edit\\n", encoding="utf-8")
out.write_bytes(b"actual content\\n")
receipt = {
    "exit_code": 0,
    "output_path": str(out),
    "output_sha256": "0" * 64,
    "severity_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0},
}
meta.write_text(json.dumps(receipt), encoding="utf-8")
print(json.dumps(receipt))
""",
        )

        cases = [
            ("missing_executable", str(missing_bin.as_posix()), 10.0),
            ("timeout", _cmd_str(sys.executable, sleep_stub), 0.4),
            ("nonzero_exit_3", _cmd_str(sys.executable, exit3_stub), 10.0),
            ("empty_diff_and_output", _cmd_str(sys.executable, empty_stub), 10.0),
            ("bad_output_sha256", _cmd_str(sys.executable, bad_sha_stub), 10.0),
        ]

        for label, challenger_cmd, timeout in cases:
            with self.subTest(failure_mode=label):
                argv = self._base_cli_args(
                    challenger_cmd=challenger_cmd,
                    oracle_cmd=_cmd_str(sys.executable, self.pass_oracle),
                    challenger_k=1 if label == "timeout" else 2,
                    timeout=timeout,
                )
                rc, stdout, stderr = _invoke_main(self.mod, argv)
                self.assertEqual(rc, 1, f"{label}: expected exit 1, got {rc}; stderr={stderr}")
                payload = json.loads(stdout)
                bt = payload["borax_tournament"]
                self._assert_receipt_schema(bt)
                self.assertIn(bt["verdict"], {"no_winner", "error"}, f"{label}: bad verdict {bt['verdict']}")
                self.assertIsNone(bt["winner_id"], f"{label}: expected no winner")
                self.assertEqual(bt["leaked_worktrees"], 0, f"{label}: leaked worktrees")
                self.assertEqual(bt["leaked_refs"], 0, f"{label}: leaked refs")
                if label == "timeout":
                    self.assertTrue(
                        all(c["challenger_exit"] == 124 for c in bt["candidates"]),
                        f"Expected challenger_exit==124, got {[c['challenger_exit'] for c in bt['candidates']]}",
                    )
                self._assert_zero_leaks()

    # ------------------------------------------------------------------
    # 4. Winner selection & deterministic tie-break
    # ------------------------------------------------------------------
    def test_winner_selection_and_deterministic_tie_break(self) -> None:
        challenger_diff_stub = _make_stub_script(
            self.stubs_dir,
            "challenger_diff.py",
            """
import hashlib, json, os, sys
from pathlib import Path

wt = Path(os.environ["RSI_WORKTREE"])
meta = Path(os.environ["RSI_META_JSON"])
out = Path(os.environ["RSI_OUTPUT_PATH"])
cid = os.environ["RSI_CANDIDATE_ID"]
mode = sys.argv[1]

if mode == "oracle_split":
    lines = ["VALUE = 1", f"# marker {cid}"]
elif mode == "diff_size":
    if cid == "cand-1":
        lines = ["VALUE = 1"] + [f"# line {i}" for i in range(10)]
    else:
        lines = ["VALUE = 1"] + [f"# line {i}" for i in range(3)]
else:
    lines = ["VALUE = 1", f"# fail {cid}"]

(wt / "app.py").write_text("\\n".join(lines) + "\\n", encoding="utf-8")
(wt / "candidate_id.txt").write_text(cid, encoding="utf-8") if mode == "oracle_split" else None
content = f"mode={mode} cid={cid}\\n".encode("utf-8")
out.write_bytes(content)
receipt = {
    "exit_code": 0,
    "output_path": str(out),
    "output_sha256": hashlib.sha256(content).hexdigest(),
    "severity_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0},
}
meta.write_text(json.dumps(receipt), encoding="utf-8")
print(json.dumps(receipt))
""",
        )

        # (a) cand-1 fails oracle, cand-2 passes oracle with diff -> cand-2 wins.
        oracle_only_cand2 = _make_stub_script(
            self.stubs_dir,
            "oracle_cand2.py",
            """
import sys
from pathlib import Path
cid = Path("candidate_id.txt").read_text(encoding="utf-8").strip()
sys.exit(0 if cid == "cand-2" else 1)
""",
        )
        rc, stdout, stderr = _invoke_main(
            self.mod,
            self._base_cli_args(
                challenger_cmd=_cmd_str(sys.executable, challenger_diff_stub, "oracle_split"),
                oracle_cmd=_cmd_str(sys.executable, oracle_only_cand2),
            ),
        )
        self.assertEqual(rc, 0, f"(a) expected exit 0, got {rc}; stderr={stderr}")
        bt_a = json.loads(stdout)["borax_tournament"]
        self._assert_receipt_schema(bt_a)
        self.assertEqual(bt_a["winner_id"], "cand-2")
        self.assertEqual(bt_a["verdict"], "winner")
        self._assert_zero_leaks()

        # (b) Both pass oracle; cand-1 has 10 diff lines, cand-2 has 3 -> cand-2 wins.
        rc, stdout, stderr = _invoke_main(
            self.mod,
            self._base_cli_args(
                challenger_cmd=_cmd_str(sys.executable, challenger_diff_stub, "diff_size"),
                oracle_cmd=_cmd_str(sys.executable, self.pass_oracle),
            ),
        )
        self.assertEqual(rc, 0, f"(b) expected exit 0, got {rc}; stderr={stderr}")
        bt_b = json.loads(stdout)["borax_tournament"]
        self._assert_receipt_schema(bt_b)
        self.assertEqual(bt_b["winner_id"], "cand-2")
        self.assertEqual(bt_b["verdict"], "winner")
        cands_b = {c["id"]: c for c in bt_b["candidates"]}
        self.assertEqual(cands_b["cand-1"]["diff_lines"], 10)
        self.assertEqual(cands_b["cand-2"]["diff_lines"], 3)
        self._assert_zero_leaks()

        # (c) Both fail oracle -> no_winner, exit 1, zero leaks.
        rc, stdout, stderr = _invoke_main(
            self.mod,
            self._base_cli_args(
                challenger_cmd=_cmd_str(sys.executable, challenger_diff_stub, "both_fail"),
                oracle_cmd=_cmd_str(sys.executable, self.fail_oracle),
            ),
        )
        self.assertEqual(rc, 1, f"(c) expected exit 1, got {rc}; stderr={stderr}")
        bt_c = json.loads(stdout)["borax_tournament"]
        self._assert_receipt_schema(bt_c)
        self.assertEqual(bt_c["verdict"], "no_winner")
        self.assertIsNone(bt_c["winner_id"])
        self.assertEqual(bt_c["leaked_worktrees"], 0)
        self.assertEqual(bt_c["leaked_refs"], 0)
        self._assert_zero_leaks()

    # ------------------------------------------------------------------
    # 5. CLI validation & trust boundary
    # ------------------------------------------------------------------
    def test_cli_validation_errors(self) -> None:
        # --mode challenger without --oracle-cmd -> exit 2
        rc, _, _ = _invoke_main(
            self.mod,
            ["--ops-dir", str(self.ops_dir), "--mode", "challenger", "--json"],
        )
        self.assertEqual(rc, 2)

        # --challenger-k 0 -> exit 2
        rc, _, _ = _invoke_main(
            self.mod,
            [
                "--ops-dir", str(self.ops_dir),
                "--mode", "challenger",
                "--oracle-cmd", _cmd_str(sys.executable, self.pass_oracle),
                "--challenger-k", "0",
                "--json",
            ],
        )
        self.assertEqual(rc, 2)

        # --timeout 0 -> exit 2
        rc, _, _ = _invoke_main(
            self.mod,
            [
                "--ops-dir", str(self.ops_dir),
                "--mode", "challenger",
                "--oracle-cmd", _cmd_str(sys.executable, self.pass_oracle),
                "--timeout", "0",
                "--json",
            ],
        )
        self.assertEqual(rc, 2)

    def test_default_challenger_cmd_trust_boundary(self) -> None:
        repo_script = self.repo_root / "scripts" / "invoke_astra_portable.py"
        repo_script.parent.mkdir(parents=True, exist_ok=True)
        repo_script.write_text("# trusted\n", encoding="utf-8")

        fake_wt = self.tmp_root / "fake_wt"
        wt_script = fake_wt / "scripts" / "invoke_astra_portable.py"
        wt_script.parent.mkdir(parents=True, exist_ok=True)
        wt_script.write_text("# untrusted worktree copy\n", encoding="utf-8")

        meta_path = self.tmp_root / "meta.json"
        out_path = self.tmp_root / "out.txt"
        argv = self.mod._build_default_challenger_cmd(
            self.repo_root,
            fake_wt,
            meta_path,
            out_path,
            30.0,
            "audit prompt",
        )
        self.assertIsInstance(argv, list)
        self.assertIn(str(repo_script.resolve()), [str(Path(a).resolve()) for a in argv if a.endswith(".py")])
        self.assertNotIn(str(wt_script.resolve()), [str(Path(a).resolve()) for a in argv if a.endswith(".py")])

    # ------------------------------------------------------------------
    # 6. Backward compatibility
    # ------------------------------------------------------------------
    def test_backward_compatibility_without_borax_flags(self) -> None:
        report = self.mod.generate_report(ops_dir=self.ops_dir, repo=None, min_frequency=1)
        self.assertNotIn("borax_tournament", report)

        rc, stdout, stderr = _invoke_main(
            self.mod,
            ["--ops-dir", str(self.ops_dir), "--json"],
        )
        self.assertEqual(rc, 0, f"Expected exit 0, got {rc}; stderr={stderr}")
        payload = json.loads(stdout)
        self.assertNotIn("borax_tournament", payload)

    # ------------------------------------------------------------------
    # 7. Hardening regressions (Findings #5, #6, #7, #21, #22, #23)
    # ------------------------------------------------------------------
    def _make_ok_challenger_stub(self, name: str = "challenger_ok_reg.py") -> Path:
        return _make_stub_script(
            self.stubs_dir,
            name,
            """
import hashlib, json, os
from pathlib import Path

wt = Path(os.environ["RSI_WORKTREE"])
meta = Path(os.environ["RSI_META_JSON"])
out = Path(os.environ["RSI_OUTPUT_PATH"])
cid = os.environ["RSI_CANDIDATE_ID"]

(wt / "app.py").write_text(f"VALUE = 2\\n# {cid}\\n", encoding="utf-8")
content = f"patch for {cid}\\n".encode("utf-8")
out.write_bytes(content)
receipt = {
    "exit_code": 0,
    "output_path": str(out),
    "output_sha256": hashlib.sha256(content).hexdigest(),
    "severity_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0},
}
meta.write_text(json.dumps(receipt), encoding="utf-8")
print(json.dumps(receipt))
""",
        )

    def test_default_challenger_cmd_flags_and_shorter_inner_timeout(self) -> None:
        repo_script = self.repo_root / "scripts" / "invoke_astra_portable.py"
        repo_script.parent.mkdir(parents=True, exist_ok=True)
        repo_script.write_text("# trusted\n", encoding="utf-8")

        fake_wt = self.tmp_root / "fake_wt_flags"
        meta_path = self.tmp_root / "meta_flags.json"
        out_path = self.tmp_root / "out_flags.txt"

        argv_30 = self.mod._build_default_challenger_cmd(
            self.repo_root,
            fake_wt,
            meta_path,
            out_path,
            30.0,
            "audit prompt",
        )
        self.assertIn("--no-worktree", argv_30)
        self.assertIn("--policy-root", argv_30)
        pr_idx = argv_30.index("--policy-root")
        self.assertEqual(argv_30[pr_idx + 1], str(self.repo_root.resolve()))
        self.assertIn("--timeout", argv_30)
        to_idx_30 = argv_30.index("--timeout")
        self.assertEqual(int(argv_30[to_idx_30 + 1]), 25)

        argv_5 = self.mod._build_default_challenger_cmd(
            self.repo_root,
            fake_wt,
            meta_path,
            out_path,
            5.0,
            "audit prompt",
        )
        self.assertIn("--no-worktree", argv_5)
        self.assertIn("--policy-root", argv_5)
        self.assertEqual(argv_5[argv_5.index("--policy-root") + 1], str(self.repo_root.resolve()))
        inner_5 = int(argv_5[argv_5.index("--timeout") + 1])
        self.assertGreaterEqual(inner_5, 1)
        self.assertLess(inner_5, 5)

    def test_worktree_list_probe_failure_fails_closed(self) -> None:
        stub = self._make_ok_challenger_stub("challenger_wt_probe_fail.py")
        real_run_git = self.mod._run_git

        def _fake_run_git(repo_dir: Path, args: list[str], *, timeout: float = 60.0) -> tuple[int, str, str]:
            if list(args) == ["worktree", "list", "--porcelain"]:
                return 124, "", "git_timeout"
            return real_run_git(repo_dir, args, timeout=timeout)

        argv = self._base_cli_args(
            challenger_cmd=_cmd_str(sys.executable, stub),
            oracle_cmd=_cmd_str(sys.executable, self.pass_oracle),
            challenger_k=1,
        )
        with mock.patch.object(self.mod, "_run_git", side_effect=_fake_run_git):
            rc, stdout, stderr = _invoke_main(self.mod, argv)

        self.assertEqual(rc, 1, f"Expected exit 1, got {rc}; stderr={stderr}")
        bt = json.loads(stdout)["borax_tournament"]
        self._assert_receipt_schema(bt)
        self.assertEqual(bt["verdict"], "error")
        self.assertIsNone(bt["winner_id"])
        self.assertIs(bt["cleanup_verified"], False)
        self.assertIsNone(bt["leaked_worktrees"])
        self.assertTrue(bt["cleanup_errors"])

    def test_for_each_ref_probe_failure_fails_closed(self) -> None:
        stub = self._make_ok_challenger_stub("challenger_ref_probe_fail.py")
        real_run_git = self.mod._run_git

        def _fake_run_git(repo_dir: Path, args: list[str], *, timeout: float = 60.0) -> tuple[int, str, str]:
            if list(args) == ["for-each-ref", "--format=%(refname)"]:
                return 124, "", "git_timeout"
            return real_run_git(repo_dir, args, timeout=timeout)

        argv = self._base_cli_args(
            challenger_cmd=_cmd_str(sys.executable, stub),
            oracle_cmd=_cmd_str(sys.executable, self.pass_oracle),
            challenger_k=1,
        )
        with mock.patch.object(self.mod, "_run_git", side_effect=_fake_run_git):
            rc, stdout, stderr = _invoke_main(self.mod, argv)

        self.assertEqual(rc, 1, f"Expected exit 1, got {rc}; stderr={stderr}")
        bt = json.loads(stdout)["borax_tournament"]
        self._assert_receipt_schema(bt)
        self.assertEqual(bt["verdict"], "error")
        self.assertIsNone(bt["winner_id"])
        self.assertIs(bt["cleanup_verified"], False)
        self.assertIsNone(bt["leaked_refs"])
        self.assertTrue(bt["cleanup_errors"])

    def test_worktree_remove_failure_fails_closed(self) -> None:
        stub = self._make_ok_challenger_stub("challenger_wt_remove_fail.py")
        real_run_git = self.mod._run_git
        removed_targets: list[str] = []

        def _fake_run_git(repo_dir: Path, args: list[str], *, timeout: float = 60.0) -> tuple[int, str, str]:
            if len(args) >= 4 and list(args[:3]) == ["worktree", "remove", "--force"]:
                removed_targets.append(args[3])
                return 1, "", "locked"
            return real_run_git(repo_dir, args, timeout=timeout)

        argv = self._base_cli_args(
            challenger_cmd=_cmd_str(sys.executable, stub),
            oracle_cmd=_cmd_str(sys.executable, self.pass_oracle),
            challenger_k=1,
        )
        try:
            with mock.patch.object(self.mod, "_run_git", side_effect=_fake_run_git):
                rc, stdout, stderr = _invoke_main(self.mod, argv)

            self.assertEqual(rc, 1, f"Expected exit 1, got {rc}; stderr={stderr}")
            bt = json.loads(stdout)["borax_tournament"]
            self._assert_receipt_schema(bt)
            self.assertEqual(bt["verdict"], "error")
            self.assertIsNone(bt["winner_id"])
            self.assertIs(bt["cleanup_verified"], False)
            self.assertTrue(bt["cleanup_errors"])
        finally:
            for wt_target in removed_targets:
                _git(self.repo_root, "worktree", "remove", "--force", wt_target, check=False)
            _git(self.repo_root, "worktree", "prune", check=False)

    def test_incomplete_challenger_receipts_fail_closed(self) -> None:
        empty_obj_stub = _make_stub_script(
            self.stubs_dir,
            "challenger_empty_obj.py",
            """
import json, os
from pathlib import Path

wt = Path(os.environ["RSI_WORKTREE"])
meta = Path(os.environ["RSI_META_JSON"])
(wt / "app.py").write_text("VALUE = 2\\n# empty obj\\n", encoding="utf-8")
meta.write_text("{}", encoding="utf-8")
print("{}")
""",
        )
        missing_exit_stub = _make_stub_script(
            self.stubs_dir,
            "challenger_missing_exit.py",
            """
import hashlib, json, os
from pathlib import Path

wt = Path(os.environ["RSI_WORKTREE"])
meta = Path(os.environ["RSI_META_JSON"])
out = Path(os.environ["RSI_OUTPUT_PATH"])
(wt / "app.py").write_text("VALUE = 2\\n# missing exit\\n", encoding="utf-8")
content = b"patch without exit_code\\n"
out.write_bytes(content)
receipt = {
    "output_path": str(out),
    "output_sha256": hashlib.sha256(content).hexdigest(),
    "severity_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0},
}
meta.write_text(json.dumps(receipt), encoding="utf-8")
print(json.dumps(receipt))
""",
        )
        cases = [
            ("empty_obj", empty_obj_stub, "empty_challenger_receipt"),
            ("missing_exit_code", missing_exit_stub, "missing_receipt_exit_code"),
        ]
        for label, stub, expected_error in cases:
            with self.subTest(receipt_case=label):
                argv = self._base_cli_args(
                    challenger_cmd=_cmd_str(sys.executable, stub),
                    oracle_cmd=_cmd_str(sys.executable, self.pass_oracle),
                    challenger_k=1,
                )
                rc, stdout, stderr = _invoke_main(self.mod, argv)
                self.assertEqual(rc, 1, f"{label}: expected exit 1, got {rc}; stderr={stderr}")
                bt = json.loads(stdout)["borax_tournament"]
                self._assert_receipt_schema(bt)
                self.assertEqual(bt["verdict"], "error")
                self.assertIsNone(bt["winner_id"])
                self.assertEqual(bt["candidates"][0]["error"], expected_error)
                self._assert_zero_leaks()

    def test_mixed_candidate_success_and_timeout_fails_closed(self) -> None:
        mixed_stub = _make_stub_script(
            self.stubs_dir,
            "challenger_mixed_timeout.py",
            """
import hashlib, json, os, time
from pathlib import Path

cid = os.environ["RSI_CANDIDATE_ID"]
if cid == "cand-2":
    time.sleep(10.0)

wt = Path(os.environ["RSI_WORKTREE"])
meta = Path(os.environ["RSI_META_JSON"])
out = Path(os.environ["RSI_OUTPUT_PATH"])
(wt / "app.py").write_text(f"VALUE = 2\\n# {cid}\\n", encoding="utf-8")
content = f"patch for {cid}\\n".encode("utf-8")
out.write_bytes(content)
receipt = {
    "exit_code": 0,
    "output_path": str(out),
    "output_sha256": hashlib.sha256(content).hexdigest(),
    "severity_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0},
}
meta.write_text(json.dumps(receipt), encoding="utf-8")
print(json.dumps(receipt))
""",
        )
        argv = self._base_cli_args(
            challenger_cmd=_cmd_str(sys.executable, mixed_stub),
            oracle_cmd=_cmd_str(sys.executable, self.pass_oracle),
            challenger_k=2,
            timeout=2.0,
        )
        rc, stdout, stderr = _invoke_main(self.mod, argv)
        self.assertEqual(rc, 1, f"Expected exit 1, got {rc}; stderr={stderr}")
        bt = json.loads(stdout)["borax_tournament"]
        self._assert_receipt_schema(bt)
        self.assertEqual(bt["verdict"], "error")
        self.assertIsNone(bt["winner_id"])
        by_id = {c["id"]: c for c in bt["candidates"]}
        self.assertEqual(by_id["cand-2"]["challenger_exit"], 124)
        self._assert_zero_leaks()

    def test_astra_borax_hunt_without_oracle_cmd_rejected(self) -> None:
        rc, _, stderr = _invoke_main(
            self.mod,
            ["--ops-dir", str(self.ops_dir), "--astra-borax-hunt", "--json"],
        )
        self.assertEqual(rc, 2)
        self.assertTrue(stderr.strip(), "Expected stderr message for missing --oracle-cmd")

        report = self.mod.generate_report(ops_dir=self.ops_dir, repo=None, min_frequency=1)
        real_run_git = self.mod._run_git
        worktree_add_called = False

        def _guard_run_git(repo_dir: Path, args: list[str], *, timeout: float = 60.0) -> tuple[int, str, str]:
            nonlocal worktree_add_called
            if len(args) >= 2 and list(args[:2]) == ["worktree", "add"]:
                worktree_add_called = True
            return real_run_git(repo_dir, args, timeout=timeout)

        with mock.patch.object(self.mod, "_run_git", side_effect=_guard_run_git):
            bt = self.mod.run_borax_tournament(
                report,
                repo_root=self.repo_root,
                worktree_root=self.worktree_root,
                oracle_cmd="",
            )

        self.assertFalse(worktree_add_called, "worktree add must never be called without oracle_cmd")
        self.assertEqual(bt["verdict"], "error")
        self.assertIsNone(bt["winner_id"])
        self.assertEqual(bt["error"], "missing_oracle_cmd")

    def test_committed_candidate_diff_and_winner_patch_persistence(self) -> None:
        commit_stub = _make_stub_script(
            self.stubs_dir,
            "challenger_commit.py",
            """
import hashlib, json, os, subprocess
from pathlib import Path

wt = Path(os.environ["RSI_WORKTREE"])
meta = Path(os.environ["RSI_META_JSON"])
out = Path(os.environ["RSI_OUTPUT_PATH"])
cid = os.environ["RSI_CANDIDATE_ID"]

(wt / "app.py").write_text("VALUE = 1\\n# committed fix\\n", encoding="utf-8")
subprocess.run(["git", "add", "app.py"], cwd=str(wt), check=True)
subprocess.run(["git", "commit", "-m", "candidate fix"], cwd=str(wt), check=True)

content = f"committed patch for {cid}\\n".encode("utf-8")
out.write_bytes(content)
receipt = {
    "exit_code": 0,
    "output_path": str(out),
    "output_sha256": hashlib.sha256(content).hexdigest(),
    "severity_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0},
}
meta.write_text(json.dumps(receipt), encoding="utf-8")
print(json.dumps(receipt))
""",
        )
        argv = self._base_cli_args(
            challenger_cmd=_cmd_str(sys.executable, commit_stub),
            oracle_cmd=_cmd_str(sys.executable, self.pass_oracle),
            challenger_k=1,
        )
        rc, stdout, stderr = _invoke_main(self.mod, argv)
        self.assertEqual(rc, 0, f"Expected exit 0, got {rc}; stderr={stderr}")
        bt = json.loads(stdout)["borax_tournament"]
        self._assert_receipt_schema(bt)
        self.assertEqual(bt["verdict"], "winner")
        self.assertIsNotNone(bt["winner_id"])

        winner = next(c for c in bt["candidates"] if c["id"] == bt["winner_id"])
        self.assertGreater(winner["diff_lines"], 0)

        patch_text = bt["winner_patch"]
        self.assertIsInstance(patch_text, str)
        self.assertTrue(patch_text)
        self.assertIn("# committed fix", patch_text)

        patch_path = Path(bt["winner_patch_path"])
        self.assertTrue(patch_path.is_file(), f"Missing winner_patch_path: {patch_path}")
        self.assertEqual(patch_path.read_text(encoding="utf-8"), patch_text)
        self.assertEqual(
            bt["winner_patch_sha256"],
            hashlib.sha256(patch_text.encode("utf-8")).hexdigest(),
        )
        self._assert_zero_leaks()


if __name__ == "__main__":
    unittest.main()
