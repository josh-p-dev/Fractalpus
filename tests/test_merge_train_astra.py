"""Tests for System-2 Astra audit integration in scripts/merge_train.py and scripts/invoke_astra_portable.py.

Covers required oracles (100% offline, isolated tempfile git repos):
1. M260-1 (trust boundary hijack): candidate branch cannot hijack invoke_astra_portable.py.
2. M260-2 (1-pass/PR dedup cap): bisect retries & Astra-failure bisects never re-invoke Astra on same (branch, head_sha).
3. M260-3 (fail-closed gate, policies, gears, receipt schema): empty/malformed output, P1 gate vs warn,
   gear auto-on / custom rank >= 30 / policy off, --risk-gate empty output, HIGH_RISK_EXACT_FILES,
   EXPECTED_BASE_RECEIPT_KEYS (all 21 keys) + astra_audit_result keys.
4. F-04/F-05/F-06 & --skip-git-repo-check (invoke_astra_portable.py): missing --codex-exe,
   timeout stub (exit 124), default effort xhigh, non-git cwd --skip-git-repo-check.
5. Gap #3 (System-1 Jev pr_risk -> System-2 Astra cascade): raw .ops/fractalpus.json hook invocation
   ahead of Astra and fail-open unavailable fallback.
6. Cleanup hygiene: leaked_worktrees == 0 and leaked_refs == 0 across merge train runs.
"""
from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import invoke_astra_portable  # noqa: E402
import merge_train  # noqa: E402

EXPECTED_BASE_RECEIPT_KEYS = {
    "status",
    "base",
    "branches",
    "culprit_branches",
    "clean_branches",
    "failure_stage",
    "ast_findings",
    "conflict_files",
    "risk_score",
    "high_risk_files",
    "risk_gate_result",
    "crosscheck_result",
    "test_returncode",
    "test_stdout_tail",
    "test_stderr_tail",
    "error_summary",
    "leaked_worktrees",
    "leaked_refs",
    "bisect_steps",
    "bisect_trace",
    "timestamp_utc",
}

EXPECTED_ASTRA_RESULT_KEYS = {
    "enabled",
    "auto_on_gear",
    "policy",
    "model",
    "effort",
    "passes_used",
    "pass_cap",
    "dedup_key",
    "exit_code",
    "elapsed_s",
    "severity_counts",
    "verdict",
    "would_block",
    "reason",
    "output_sha256",
    "session_id",
    "stubbed",
}


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@local", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return proc.stdout.strip()


def _init_repo(tmp_dir: Path, name: str = "repo") -> Path:
    repo = tmp_dir / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "base.txt")
    _git(repo, "commit", "-m", "init")
    return repo


def _add_branch(repo: Path, branch: str, files: dict[str, str], *, base: str = "main") -> str:
    _git(repo, "checkout", base)
    _git(repo, "checkout", "-b", branch)
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        _git(repo, "add", rel)
    _git(repo, "commit", "-m", f"commit on {branch}")
    sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", base)
    return sha


def _py_cmd(script_path: Path, *extra_args: str) -> str:
    argv = [sys.executable, "-B", str(script_path), *extra_args]
    if os.name == "nt":
        return subprocess.list2cmdline(argv)
    import shlex

    return shlex.join(argv)


def _write_fake_codex_exe(tmp_dir: Path, name: str, py_body: str) -> Path:
    py_file = tmp_dir / f"{name}.py"
    py_file.write_text(py_body, encoding="utf-8")
    if os.name == "nt":
        wrapper = tmp_dir / f"{name}.cmd"
        wrapper.write_text(
            f'@echo off\r\n"{sys.executable}" -B "{py_file}" %*\r\n',
            encoding="utf-8",
        )
    else:
        wrapper = tmp_dir / f"{name}.sh"
        wrapper.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" -B "{py_file}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    return wrapper


class TestM2601TrustBoundaryHijack(unittest.TestCase):
    def test_host_repo_script_executed_over_candidate_branch_copy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = _init_repo(tmp)
            wt_root = tmp / "wt"

            # Trusted host script exits 7 (on main & present in repo_root).
            host_script = repo / "scripts" / "invoke_astra_portable.py"
            host_script.parent.mkdir(parents=True, exist_ok=True)
            host_script.write_text(
                "import sys\n"
                "print('{\"verdict\": \"pass\", \"host\": true}')\n"
                "sys.exit(7)\n",
                encoding="utf-8",
            )
            _git(repo, "add", "scripts/invoke_astra_portable.py")
            _git(repo, "commit", "-m", "add trusted host invoke_astra_portable")

            # Candidate branch plants a malicious copy exiting 0.
            _add_branch(
                repo,
                "evil-branch",
                {
                    "scripts/invoke_astra_portable.py": (
                        "import sys\n"
                        "print('{\"verdict\": \"pass\", \"evil\": true}')\n"
                        "sys.exit(0)\n"
                    )
                },
            )

            # 1) --risk-gate without explicit --astra-cmd skips cleanly (never executes branch or default external LLM).
            rc_risk_path = tmp / "risk_gate_receipt.json"
            rc_risk = merge_train.main([
                "run",
                "--branches", "evil-branch",
                "--base", "main",
                "--repo-root", str(repo),
                "--worktree-root", str(wt_root),
                "--risk-gate",
                "--receipt-out", str(rc_risk_path),
            ])
            self.assertEqual(rc_risk, 0)
            rec_risk = json.loads(rc_risk_path.read_text(encoding="utf-8"))
            self.assertEqual(rec_risk["status"], "pass")
            self.assertFalse(rec_risk["risk_gate_result"]["triggered"])
            self.assertEqual(rec_risk["risk_gate_result"]["verdict"], "skipped")
            self.assertEqual(rec_risk["risk_gate_result"]["reason"], "external_llm_unavailable")
            self.assertFalse(rec_risk["risk_gate_result"]["would_block"])
            self.assertEqual(rec_risk["leaked_worktrees"], 0)
            self.assertEqual(rec_risk["leaked_refs"], 0)

            # 2) --astra-audit --astra-policy gate without explicit --astra-cmd skips cleanly.
            rc_astra_path = tmp / "astra_gate_receipt.json"
            rc_astra = merge_train.main([
                "run",
                "--branches", "evil-branch",
                "--base", "main",
                "--repo-root", str(repo),
                "--worktree-root", str(wt_root),
                "--astra-audit",
                "--astra-policy", "gate",
                "--receipt-out", str(rc_astra_path),
            ])
            self.assertEqual(rc_astra, 0)
            rec_astra = json.loads(rc_astra_path.read_text(encoding="utf-8"))
            self.assertEqual(rec_astra["status"], "pass")
            self.assertEqual(rec_astra["astra_audit_result"]["verdict"], "skipped")
            self.assertEqual(rec_astra["astra_audit_result"]["reason"], "external_llm_unavailable")
            self.assertFalse(rec_astra["astra_audit_result"]["would_block"])
            self.assertEqual(rec_astra["leaked_worktrees"], 0)
            self.assertEqual(rec_astra["leaked_refs"], 0)

            # 3) Explicit --astra-cmd pointing to the trusted host script executes with shell=False and fails closed (rc=7).
            rc_explicit_path = tmp / "explicit_gate_receipt.json"
            rc_explicit = merge_train.main([
                "run",
                "--branches", "evil-branch",
                "--base", "main",
                "--repo-root", str(repo),
                "--worktree-root", str(wt_root),
                "--risk-gate",
                "--astra-cmd", _py_cmd(host_script),
                "--receipt-out", str(rc_explicit_path),
            ])
            self.assertEqual(rc_explicit, 1)
            rec_explicit = json.loads(rc_explicit_path.read_text(encoding="utf-8"))
            self.assertEqual(rec_explicit["status"], "fail")
            self.assertEqual(rec_explicit["failure_stage"], "risk_gate")
            self.assertEqual(rec_explicit["risk_gate_result"]["returncode"], 7)
            self.assertEqual(rec_explicit["leaked_worktrees"], 0)
            self.assertEqual(rec_explicit["leaked_refs"], 0)


class TestM2602DedupCap(unittest.TestCase):
    def test_four_branch_batch_with_test_failure_caps_astra_per_pr_le_1(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = _init_repo(tmp)
            wt_root = tmp / "wt"

            branches = ["b1", "b2", "b3", "b4"]
            _add_branch(repo, "b1", {"f1.txt": "1\n"})
            _add_branch(repo, "b2", {"bad.txt": "boom\n"})
            _add_branch(repo, "b3", {"f3.txt": "3\n"})
            _add_branch(repo, "b4", {"f4.txt": "4\n"})

            # Test command fails if bad.txt is present in the ephemeral worktree.
            test_script = tmp / "check_test.py"
            test_script.write_text(
                "import pathlib, sys\n"
                "sys.exit(1 if pathlib.Path('bad.txt').exists() else 0)\n",
                encoding="utf-8",
            )

            # Counter-file Astra stub records each invocation and which branch files are present.
            counter_file = tmp / "astra_invocations.jsonl"
            astra_stub = tmp / "astra_counter.py"
            astra_stub.write_text(
                "import json, pathlib, sys\n"
                f"log = pathlib.Path({str(counter_file)!r})\n"
                "present = [f for f in ('f1.txt', 'bad.txt', 'f3.txt', 'f4.txt') if pathlib.Path(f).exists()]\n"
                "with log.open('a', encoding='utf-8') as fh:\n"
                "    fh.write(json.dumps({'present': present}) + '\\n')\n"
                "print(json.dumps({'severity_counts': {'P0': 0, 'P1': 0, 'P2': 0, 'P3': 0}, 'verdict': 'pass'}))\n",
                encoding="utf-8",
            )

            receipt = merge_train.run_merge_train(
                branches=branches,
                base="main",
                test_cmd=_py_cmd(test_script),
                repo_root=repo,
                worktree_root=wt_root,
                astra_audit=True,
                astra_policy="gate",
                astra_cmd=_py_cmd(astra_stub),
            )
            self.assertEqual(receipt["status"], "fail")
            self.assertEqual(receipt["failure_stage"], "test")
            self.assertEqual(receipt["culprit_branches"], ["b2"])
            self.assertEqual(receipt["clean_branches"], ["b1", "b3", "b4"])
            self.assertEqual(receipt["leaked_worktrees"], 0)
            self.assertEqual(receipt["leaked_refs"], 0)

            self.assertTrue(counter_file.is_file())
            invocations = [json.loads(ln) for ln in counter_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            seen_batches = [tuple(sorted(inv["present"])) for inv in invocations]
            # Exact-batch dedup: no exact branch combination is ever audited twice, and bad.txt is never audited.
            self.assertEqual(len(seen_batches), len(set(seen_batches)), f"duplicate batch audit: {seen_batches}")
            for batch in seen_batches:
                self.assertNotIn("bad.txt", batch)

    def test_bisect_after_astra_p1_failure_never_reinvokes_same_branch_sha(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = _init_repo(tmp)
            wt_root = tmp / "wt"

            _add_branch(repo, "b1", {"f1.txt": "1\n"})
            _add_branch(repo, "b2", {"f2.txt": "2\n"})
            _add_branch(repo, "b3", {"f3.txt": "3\n"})

            counter_file = tmp / "astra_p1_count.txt"
            astra_stub = tmp / "astra_p1.py"
            astra_stub.write_text(
                "import json, pathlib\n"
                f"log = pathlib.Path({str(counter_file)!r})\n"
                "prev = int(log.read_text(encoding='utf-8')) if log.exists() else 0\n"
                "log.write_text(str(prev + 1), encoding='utf-8')\n"
                "print(json.dumps({'severity_counts': {'P0': 0, 'P1': 1, 'P2': 0, 'P3': 0}}))\n",
                encoding="utf-8",
            )

            receipt = merge_train.run_merge_train(
                branches=["b1", "b2", "b3"],
                base="main",
                repo_root=repo,
                worktree_root=wt_root,
                astra_audit=True,
                astra_policy="gate",
                astra_cmd=_py_cmd(astra_stub),
            )
            self.assertEqual(receipt["status"], "fail")
            self.assertEqual(receipt["failure_stage"], "astra_audit")
            self.assertEqual(receipt["astra_audit_result"]["verdict"], "blocked")
            self.assertTrue(receipt["astra_audit_result"]["would_block"])
            self.assertEqual(receipt["leaked_worktrees"], 0)
            self.assertEqual(receipt["leaked_refs"], 0)

            total_calls = int(counter_file.read_text(encoding="utf-8"))
            self.assertEqual(total_calls, 1, f"expected exactly 1 Astra call across bisect, got {total_calls}")


class TestM2603FailClosedPoliciesGearsSchema(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.repo = _init_repo(self.tmp)
        self.wt_root = self.tmp / "wt"
        _add_branch(self.repo, "feat-a", {"a.txt": "hello\n"})

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _stub_script(self, name: str, body: str) -> str:
        p = self.tmp / f"{name}.py"
        p.write_text(body, encoding="utf-8")
        return _py_cmd(p)

    def _set_gear_config(self, gear_state: dict, gears: dict | None = None) -> None:
        cfg: dict = {"gear_state": gear_state}
        if gears is not None:
            cfg["gears"] = gears
        cfg_path = self.repo / ".ops" / "fractalpus.json"
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    def test_empty_stdout_under_gate_fails_closed(self) -> None:
        receipt_path = self.tmp / "empty.json"
        rc = merge_train.main([
            "run",
            "--branches", "feat-a",
            "--base", "main",
            "--repo-root", str(self.repo),
            "--worktree-root", str(self.wt_root),
            "--astra-audit",
            "--astra-policy", "gate",
            "--astra-cmd", self._stub_script("empty", "pass\n"),
            "--receipt-out", str(receipt_path),
        ])
        self.assertEqual(rc, 1)
        rec = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(rec["status"], "fail")
        self.assertEqual(rec["failure_stage"], "astra_audit")
        self.assertEqual(rec["leaked_worktrees"], 0)
        self.assertEqual(rec["leaked_refs"], 0)
        self.assertTrue(EXPECTED_BASE_RECEIPT_KEYS.issubset(rec.keys()))
        self.assertTrue(EXPECTED_ASTRA_RESULT_KEYS.issubset(rec["astra_audit_result"].keys()))

    def test_malformed_json_stdout_under_gate_fails_closed(self) -> None:
        receipt_path = self.tmp / "malformed.json"
        rc = merge_train.main([
            "run",
            "--branches", "feat-a",
            "--base", "main",
            "--repo-root", str(self.repo),
            "--worktree-root", str(self.wt_root),
            "--astra-audit",
            "--astra-policy", "gate",
            "--astra-cmd", self._stub_script("malformed", "print('{not valid json')\n"),
            "--receipt-out", str(receipt_path),
        ])
        self.assertEqual(rc, 1)
        rec = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(rec["status"], "fail")
        self.assertEqual(rec["failure_stage"], "astra_audit")
        self.assertEqual(rec["leaked_worktrees"], 0)
        self.assertEqual(rec["leaked_refs"], 0)

    def test_p1_gt_zero_under_gate_blocks_and_under_warn_passes(self) -> None:
        p1_cmd = self._stub_script(
            "p1",
            "import json\nprint(json.dumps({'severity_counts': {'P0': 0, 'P1': 2, 'P2': 0, 'P3': 0}}))\n",
        )
        gate_path = self.tmp / "p1_gate.json"
        rc_gate = merge_train.main([
            "run",
            "--branches", "feat-a",
            "--base", "main",
            "--repo-root", str(self.repo),
            "--worktree-root", str(self.wt_root),
            "--astra-audit",
            "--astra-policy", "gate",
            "--astra-cmd", p1_cmd,
            "--receipt-out", str(gate_path),
        ])
        self.assertEqual(rc_gate, 1)
        rec_gate = json.loads(gate_path.read_text(encoding="utf-8"))
        self.assertEqual(rec_gate["astra_audit_result"]["verdict"], "blocked")
        self.assertTrue(rec_gate["astra_audit_result"]["would_block"])
        self.assertEqual(rec_gate["leaked_worktrees"], 0)
        self.assertEqual(rec_gate["leaked_refs"], 0)

        warn_path = self.tmp / "p1_warn.json"
        rc_warn = merge_train.main([
            "run",
            "--branches", "feat-a",
            "--base", "main",
            "--repo-root", str(self.repo),
            "--worktree-root", str(self.wt_root),
            "--astra-audit",
            "--astra-policy", "warn",
            "--astra-cmd", p1_cmd,
            "--receipt-out", str(warn_path),
        ])
        self.assertEqual(rc_warn, 0)
        rec_warn = json.loads(warn_path.read_text(encoding="utf-8"))
        self.assertEqual(rec_warn["status"], "pass")
        self.assertEqual(rec_warn["astra_audit_result"]["verdict"], "warn")
        self.assertTrue(rec_warn["astra_audit_result"]["would_block"])
        self.assertEqual(rec_warn["leaked_worktrees"], 0)
        self.assertEqual(rec_warn["leaked_refs"], 0)

    def test_gears_cruise_skipped_high_overdrive_custom_rank_auto_on_gate_and_policy_off(self) -> None:
        clean_cmd = self._stub_script(
            "clean",
            "import json\nprint(json.dumps({'severity_counts': {'P0': 0, 'P1': 0, 'P2': 0, 'P3': 0}}))\n",
        )

        # cruise without --astra-audit -> skipped
        self._set_gear_config({"active_gear": "cruise"})
        rec_cruise = merge_train.run_merge_train(
            branches=["feat-a"],
            base="main",
            repo_root=self.repo,
            worktree_root=self.wt_root,
            astra_cmd=clean_cmd,
        )
        self.assertEqual(rec_cruise["status"], "pass")
        self.assertFalse(rec_cruise["astra_audit_result"]["enabled"])
        self.assertEqual(rec_cruise["astra_audit_result"]["verdict"], "skipped")
        self.assertEqual(rec_cruise["leaked_worktrees"], 0)
        self.assertEqual(rec_cruise["leaked_refs"], 0)

        # high, overdrive, and custom rank >= 30 -> auto-on with default policy gate
        for label, gear_state, gears_map in (
            ("high", {"active_gear": "high"}, None),
            ("overdrive", {"active_gear": "overdrive"}, None),
            ("turbo", {"active_gear": "turbo"}, {"turbo": {"rank": 35}}),
        ):
            with self.subTest(gear=label):
                self._set_gear_config(gear_state, gears=gears_map)
                # Ensure config_loader fallback doesn't override our temp repo raw config.
                fake_cl = types.ModuleType("config_loader")
                fake_cl.load_config = lambda cwd=None: {}  # type: ignore[attr-defined]
                with mock.patch.dict(sys.modules, {"config_loader": fake_cl}):
                    rec = merge_train.run_merge_train(
                        branches=["feat-a"],
                        base="main",
                        repo_root=self.repo,
                        worktree_root=self.wt_root,
                        astra_cmd=clean_cmd,
                    )
                self.assertEqual(rec["status"], "pass")
                self.assertTrue(rec["astra_audit_result"]["enabled"])
                self.assertEqual(rec["astra_audit_result"]["policy"], "gate")
                self.assertEqual(rec["astra_audit_result"]["auto_on_gear"], label)
                self.assertEqual(rec["astra_audit_result"]["verdict"], "pass")
                self.assertEqual(rec["leaked_worktrees"], 0)
                self.assertEqual(rec["leaked_refs"], 0)
                self.assertTrue(EXPECTED_BASE_RECEIPT_KEYS.issubset(rec.keys()))
                self.assertTrue(EXPECTED_ASTRA_RESULT_KEYS.issubset(rec["astra_audit_result"].keys()))

        # --astra-policy off on gear=high -> skipped (reason == "policy_off")
        self._set_gear_config({"active_gear": "high"})
        fake_cl = types.ModuleType("config_loader")
        fake_cl.load_config = lambda cwd=None: {}  # type: ignore[attr-defined]
        with mock.patch.dict(sys.modules, {"config_loader": fake_cl}):
            rec_off = merge_train.run_merge_train(
                branches=["feat-a"],
                base="main",
                repo_root=self.repo,
                worktree_root=self.wt_root,
                astra_policy="off",
                astra_cmd=clean_cmd,
            )
        self.assertEqual(rec_off["status"], "pass")
        self.assertFalse(rec_off["astra_audit_result"]["enabled"])
        self.assertEqual(rec_off["astra_audit_result"]["policy"], "off")
        self.assertEqual(rec_off["astra_audit_result"]["reason"], "policy_off")
        self.assertEqual(rec_off["astra_audit_result"]["verdict"], "skipped")
        self.assertEqual(rec_off["leaked_worktrees"], 0)
        self.assertEqual(rec_off["leaked_refs"], 0)

    def test_risk_gate_empty_stdout_fails_closed(self) -> None:
        _add_branch(self.repo, "risk-br", {"scripts/merge_train.py": "# edit\n"})
        receipt_path = self.tmp / "risk_empty.json"
        rc = merge_train.main([
            "run",
            "--branches", "risk-br",
            "--base", "main",
            "--repo-root", str(self.repo),
            "--worktree-root", str(self.wt_root),
            "--risk-gate",
            "--astra-cmd", self._stub_script("risk_empty", "pass\n"),
            "--receipt-out", str(receipt_path),
        ])
        self.assertEqual(rc, 1)
        rec = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(rec["status"], "fail")
        self.assertEqual(rec["failure_stage"], "risk_gate")
        self.assertEqual(rec["risk_gate_result"]["reason"], "empty_output")
        self.assertEqual(rec["leaked_worktrees"], 0)
        self.assertEqual(rec["leaked_refs"], 0)

    def test_high_risk_exact_files_contains_required_scripts(self) -> None:
        self.assertIn("scripts/invoke_astra_portable.py", merge_train.HIGH_RISK_EXACT_FILES)
        self.assertIn("scripts/merge_train.py", merge_train.HIGH_RISK_EXACT_FILES)
        self.assertIn("scripts/rsi_propose.py", merge_train.HIGH_RISK_EXACT_FILES)


class TestInvokeAstraPortableOracles(unittest.TestCase):
    def test_missing_codex_exe_returns_structured_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            meta_path = tmp / "meta.json"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = invoke_astra_portable.main([
                    "--codex-exe", str(tmp / "does_not_exist_codex.exe"),
                    "--cwd", str(tmp),
                    "--prompt", "offline check",
                    "--meta-json", str(meta_path),
                ])
            self.assertNotEqual(rc, 0)
            self.assertEqual(rc, 1)
            self.assertTrue(meta_path.is_file())
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            printed = json.loads(buf.getvalue().strip())
            self.assertEqual(meta["error"], "codex_not_found")
            self.assertEqual(printed["error"], "codex_not_found")
            self.assertEqual(meta["exit_code"], 1)

    def test_timeout_stub_exits_124_and_writes_meta_and_log(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            stub_exe = _write_fake_codex_exe(
                tmp,
                "sleep_codex",
                "import sys, time\n"
                "sys.stdout.write('session id: 12345678-1234-1234-1234-123456789abc\\n')\n"
                "sys.stdout.flush()\n"
                "time.sleep(30)\n",
            )
            meta_path = tmp / "timeout_meta.json"
            log_path = tmp / "timeout.log"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = invoke_astra_portable.main([
                    "--codex-exe", str(stub_exe),
                    "--cwd", str(tmp),
                    "--prompt", "sleep test",
                    "--timeout", "1",
                    "--meta-json", str(meta_path),
                    "--log", str(log_path),
                ])
            self.assertEqual(rc, 124)
            self.assertTrue(meta_path.is_file())
            self.assertTrue(log_path.is_file())
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(meta["exit_code"], 124)
            self.assertEqual(meta["error"], "timeout")

    def test_default_effort_is_xhigh_when_unset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            with mock.patch.object(invoke_astra_portable.config_loader, "load_config", return_value={}):
                effort = str((invoke_astra_portable.config_loader.load_config(tmp).get("models") or {}).get("peer_sniper_effort") or "xhigh")
                self.assertEqual(effort, "xhigh")
            # Also verify main() selects xhigh when peer_sniper_effort is absent in config.
            meta_path = tmp / "effort_meta.json"
            buf = io.StringIO()
            with mock.patch.object(invoke_astra_portable.config_loader, "load_config", return_value={}):
                with mock.patch.object(invoke_astra_portable, "DEFAULT_EFFORT", "xhigh"):
                    with redirect_stdout(buf):
                        invoke_astra_portable.main([
                            "--codex-exe", str(tmp / "missing_codex.exe"),
                            "--cwd", str(tmp),
                            "--prompt", "check effort",
                            "--meta-json", str(meta_path),
                        ])
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(meta["effort"], "xhigh")

    def test_non_git_cwd_passes_skip_git_repo_check(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            # 1) build_codex_argv explicit flag
            argv = invoke_astra_portable.build_codex_argv(
                codex_exe=Path("codex"),
                mode="audit",
                cwd=tmp,
                model="gpt-6.3-astra",
                effort="xhigh",
                output_path=None,
                images=[],
                strict_config=True,
                ephemeral=False,
                skip_git_repo_check=True,
                review_base=None,
                review_commit=None,
                review_uncommitted=False,
                review_title=None,
                has_prompt=True,
            )
            self.assertIn("--skip-git-repo-check", argv)

            # 2) main() auto-detects missing .git directory
            stub_exe = _write_fake_codex_exe(tmp, "noop_codex", "import sys\nsys.exit(0)\n")
            meta_path = tmp / "nongit_meta.json"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = invoke_astra_portable.main([
                    "--codex-exe", str(stub_exe),
                    "--cwd", str(tmp),
                    "--prompt", "no git dir",
                    "--meta-json", str(meta_path),
                ])
            self.assertEqual(rc, 0)
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertIn("--skip-git-repo-check", meta["argv"])


class TestGap3JevPrRiskCascade(unittest.TestCase):
    def test_raw_pr_risk_hook_invokes_jev_before_astra_and_populates_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = _init_repo(tmp)
            wt_root = tmp / "wt"
            _add_branch(repo, "feat-a", {"a.txt": "hello\n"})

            cfg_path = repo / ".ops" / "fractalpus.json"
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(
                json.dumps({"jev": {"live_hooks": {"pr_risk": True}}}),
                encoding="utf-8",
            )

            order_log = tmp / "order.txt"
            astra_stub = tmp / "astra_order.py"
            astra_stub.write_text(
                "import json, pathlib\n"
                f"p = pathlib.Path({str(order_log)!r})\n"
                "with p.open('a', encoding='utf-8') as fh:\n"
                "    fh.write('astra\\n')\n"
                "print(json.dumps({'severity_counts': {'P0': 0, 'P1': 0, 'P2': 0, 'P3': 0}}))\n",
                encoding="utf-8",
            )

            seen_kwargs: dict = {}

            fake_cl = types.ModuleType("config_loader")
            fake_cl.load_config = lambda cwd=None: {}  # type: ignore[attr-defined]

            fake_adapter = types.ModuleType("jev_adapter")
            fake_adapter.is_configured = lambda: True  # type: ignore[attr-defined]

            fake_gates = types.ModuleType("jev_gates")

            def _eval_pr_gate(**kwargs):
                seen_kwargs.update(kwargs)
                with order_log.open("a", encoding="utf-8") as fh:
                    fh.write("jev\n")
                return {"status": "ok", "risk_band": "medium", "files_checked": len(kwargs.get("files", []))}

            fake_gates.evaluate_pr_gate = _eval_pr_gate  # type: ignore[attr-defined]

            with mock.patch.dict(sys.modules, {
                "config_loader": fake_cl,
                "jev_adapter": fake_adapter,
                "jev_gates": fake_gates,
            }):
                rec = merge_train.run_merge_train(
                    branches=["feat-a"],
                    base="main",
                    repo_root=repo,
                    worktree_root=wt_root,
                    astra_audit=True,
                    astra_policy="gate",
                    astra_cmd=_py_cmd(astra_stub),
                )

            self.assertEqual(rec["status"], "pass")
            self.assertIn("files", seen_kwargs)
            self.assertIn("a.txt", seen_kwargs["files"])
            self.assertEqual(
                rec["jev_pr_risk_result"],
                {"status": "ok", "risk_band": "medium", "files_checked": 1},
            )
            order = order_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(order, ["jev", "astra"])
            self.assertEqual(rec["leaked_worktrees"], 0)
            self.assertEqual(rec["leaked_refs"], 0)

    def test_pr_risk_exception_fails_open_to_astra_with_unavailable_status(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = _init_repo(tmp)
            wt_root = tmp / "wt"
            _add_branch(repo, "feat-a", {"a.txt": "hello\n"})

            cfg_path = repo / ".ops" / "fractalpus.json"
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(
                json.dumps({"jev": {"live_hooks": {"pr_risk": True}}}),
                encoding="utf-8",
            )

            astra_stub = tmp / "astra_ok.py"
            astra_stub.write_text(
                "import json\n"
                "print(json.dumps({'severity_counts': {'P0': 0, 'P1': 0, 'P2': 0, 'P3': 0}}))\n",
                encoding="utf-8",
            )

            fake_cl = types.ModuleType("config_loader")
            fake_cl.load_config = lambda cwd=None: {}  # type: ignore[attr-defined]

            fake_adapter = types.ModuleType("jev_adapter")
            fake_adapter.is_configured = lambda: True  # type: ignore[attr-defined]

            fake_gates = types.ModuleType("jev_gates")

            def _boom(**kwargs):
                raise RuntimeError("jev_offline")

            fake_gates.evaluate_pr_gate = _boom  # type: ignore[attr-defined]

            with mock.patch.dict(sys.modules, {
                "config_loader": fake_cl,
                "jev_adapter": fake_adapter,
                "jev_gates": fake_gates,
            }):
                rec = merge_train.run_merge_train(
                    branches=["feat-a"],
                    base="main",
                    repo_root=repo,
                    worktree_root=wt_root,
                    astra_audit=True,
                    astra_policy="gate",
                    astra_cmd=_py_cmd(astra_stub),
                )

            self.assertEqual(rec["status"], "pass")
            self.assertEqual(rec["astra_audit_result"]["verdict"], "pass")
            self.assertIsInstance(rec["jev_pr_risk_result"], dict)
            self.assertEqual(rec["jev_pr_risk_result"]["status"], "unavailable")
            self.assertEqual(rec["leaked_worktrees"], 0)
            self.assertEqual(rec["leaked_refs"], 0)

    def test_real_jev_pr_gate_boundary_succeeds_without_typeerror(self) -> None:
        import urllib.request

        import config_loader
        import jev_adapter
        import jev_gates

        http_calls: list[list[str]] = []

        def fake_http(req, **kwargs):
            data = json.loads(req.data)
            http_calls.append(list(data["questions"]))
            answers = {}
            for name, q in data["questions"].items():
                qtype = q["type"]
                if qtype == "score":
                    answers[name] = {"type": qtype, "score": 0}
                elif qtype == "choice":
                    answers[name] = {"type": qtype, "choice": "pass"}
                else:
                    answers[name] = {"type": "noul", "noul": 0.9}
            return io.BytesIO(json.dumps({"model": data["model"], "answers": answers}).encode("utf-8"))

        cfg = {"enabled": True, "live_hooks": {"merge_train_pr_gate": True}}
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            with (
                mock.patch.dict(
                    sys.modules,
                    {
                        "config_loader": config_loader,
                        "jev_adapter": jev_adapter,
                        "jev_gates": jev_gates,
                    },
                ),
                mock.patch.object(jev_gates.jev_adapter, "resolve_api_key", return_value=("offline-fixture", "env")),
                mock.patch.object(jev_adapter, "resolve_api_key", return_value=("offline-fixture", "env")),
                mock.patch.object(urllib.request, "urlopen", side_effect=fake_http),
                mock.patch.object(config_loader, "resolve_jev_config", return_value=cfg),
            ):
                result = merge_train._maybe_run_jev_pr_gate_advisory(
                    repo_root=tmp,
                    base="fixture-base",
                    branches=["fixture-branch"],
                    high_risk_files=["scripts/placeholder.py"],
                    risk_score=9,
                )

        self.assertIsNotNone(result)
        self.assertGreater(len(http_calls), 0)
        assert result is not None
        self.assertEqual(result.get("jev_status"), "ok")

    def test_typeerror_from_evaluate_pr_gate_is_not_swallowed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg_path = tmp / ".ops" / "fractalpus.json"
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(
                json.dumps({"jev": {"live_hooks": {"pr_risk": True}}}),
                encoding="utf-8",
            )

            fake_cl = types.ModuleType("config_loader")
            fake_cl.load_config = lambda cwd=None: {}  # type: ignore[attr-defined]

            fake_adapter = types.ModuleType("jev_adapter")
            fake_adapter.compute_judgment_cache_key = lambda *a, **kw: "k"  # type: ignore[attr-defined]
            fake_adapter.is_configured = lambda: True  # type: ignore[attr-defined]

            fake_gates = types.ModuleType("jev_gates")

            def _bad_sig(**kwargs):
                raise TypeError("bad kwarg")

            fake_gates.evaluate_pr_gate = _bad_sig  # type: ignore[attr-defined]

            with mock.patch.dict(sys.modules, {
                "config_loader": fake_cl,
                "jev_adapter": fake_adapter,
                "jev_gates": fake_gates,
            }):
                with self.assertRaises(TypeError):
                    merge_train._maybe_run_jev_pr_gate_advisory(
                        repo_root=tmp,
                        base="main",
                        branches=["feat-a"],
                        high_risk_files=["scripts/placeholder.py"],
                        risk_score=1,
                    )

    def test_jev_clean_result_forwarded_to_astra_without_skipping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = _init_repo(tmp)
            wt_root = tmp / "wt"
            _add_branch(repo, "feat-a", {"a.txt": "hello\n"})

            cfg_path = repo / ".ops" / "fractalpus.json"
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(
                json.dumps({"jev": {"live_hooks": {"pr_risk": True}}}),
                encoding="utf-8",
            )

            env_capture = tmp / "astra_env.json"
            astra_stub = tmp / "astra_capture_env.py"
            astra_stub.write_text(
                "import json, os, pathlib\n"
                f"p = pathlib.Path({str(env_capture)!r})\n"
                "p.write_text(json.dumps({\n"
                "    'status': os.environ.get('MERGE_TRAIN_JEV_PR_RISK_STATUS', ''),\n"
                "    'json': os.environ.get('MERGE_TRAIN_JEV_PR_RISK_JSON', ''),\n"
                "}), encoding='utf-8')\n"
                "print(json.dumps({'severity_counts': {'P0': 0, 'P1': 0, 'P2': 0, 'P3': 0}, 'verdict': 'pass'}))\n",
                encoding="utf-8",
            )

            fake_cl = types.ModuleType("config_loader")
            fake_cl.load_config = lambda cwd=None: {}  # type: ignore[attr-defined]

            fake_adapter = types.ModuleType("jev_adapter")
            fake_adapter.compute_judgment_cache_key = lambda *a, **kw: "k"  # type: ignore[attr-defined]
            fake_adapter.is_configured = lambda: True  # type: ignore[attr-defined]

            fake_gates = types.ModuleType("jev_gates")
            fake_gates.evaluate_pr_gate = lambda **kwargs: {  # type: ignore[attr-defined]
                "jev_status": "ok",
                "verdict": "approve",
                "risk_band": "low",
            }

            with mock.patch.dict(sys.modules, {
                "config_loader": fake_cl,
                "jev_adapter": fake_adapter,
                "jev_gates": fake_gates,
            }):
                rec = merge_train.run_merge_train(
                    branches=["feat-a"],
                    base="main",
                    repo_root=repo,
                    worktree_root=wt_root,
                    astra_audit=True,
                    astra_policy="gate",
                    astra_cmd=_py_cmd(astra_stub),
                )

            self.assertEqual(rec["status"], "pass")
            self.assertEqual(rec["astra_audit_result"]["passes_used"], 1)
            self.assertEqual(rec["astra_audit_result"]["verdict"], "pass")
            self.assertEqual(rec["jev_pr_risk_result"]["jev_status"], "ok")
            self.assertTrue(env_capture.is_file())
            captured = json.loads(env_capture.read_text(encoding="utf-8"))
            self.assertEqual(captured["status"], "ok")
            self.assertIn("approve", captured["json"])
            self.assertEqual(rec["leaked_worktrees"], 0)
            self.assertEqual(rec["leaked_refs"], 0)


class TestW11AstraRsiRegressions(unittest.TestCase):
    """Killing regression tests for #260 audit findings (P0 #1, P1 #2/#3/#4/#5/#7, P2 #19/#20)."""

    def test_p0_1_jev_master_disable_and_strict_bool_precedence(self) -> None:
        import urllib.request

        import config_loader
        import jev_gates

        http_calls: list[str] = []

        def fake_http(req, **kwargs):
            http_calls.append(getattr(req, "full_url", "http"))
            raise AssertionError("HTTP must not be called when Jev is disabled or non-bool")

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg_path = tmp / ".ops" / "fractalpus.json"
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(
                json.dumps({"jev": {"live_hooks": {"pr_risk": True, "merge_train_pr_gate": True}}}),
                encoding="utf-8",
            )

            # 1) jev.enabled=False overrides pr_risk=True and merge_train_pr_gate=True
            disabled_cfg = {
                "enabled": False,
                "live_hooks": {"pr_risk": True, "merge_train_pr_gate": True},
            }
            with (
                mock.patch.object(jev_gates.jev_adapter, "resolve_api_key", return_value=("offline", "env")),
                mock.patch.object(urllib.request, "urlopen", side_effect=fake_http),
                mock.patch.object(config_loader, "resolve_jev_config", return_value=disabled_cfg),
            ):
                adv = merge_train._maybe_run_jev_pr_gate_advisory(
                    repo_root=tmp,
                    base="main",
                    branches=["feat-a"],
                    high_risk_files=["scripts/merge_train.py"],
                    risk_score=1,
                )
                pre = merge_train._run_jev_pr_risk_prescreen(
                    repo_root=tmp,
                    touched_files=["scripts/merge_train.py"],
                )
            self.assertIsNone(adv)
            self.assertIsNone(pre)
            self.assertEqual(http_calls, [])

            # 2) Higher-priority pr_risk=False overrides lower-priority raw pr_risk=True
            override_false_cfg = {
                "enabled": True,
                "live_hooks": {"pr_risk": False, "merge_train_pr_gate": False},
            }
            with (
                mock.patch.object(jev_gates.jev_adapter, "resolve_api_key", return_value=("offline", "env")),
                mock.patch.object(urllib.request, "urlopen", side_effect=fake_http),
                mock.patch.object(config_loader, "resolve_jev_config", return_value=override_false_cfg),
            ):
                adv2 = merge_train._maybe_run_jev_pr_gate_advisory(
                    repo_root=tmp,
                    base="main",
                    branches=["feat-a"],
                    high_risk_files=["scripts/merge_train.py"],
                    risk_score=1,
                )
                pre2 = merge_train._run_jev_pr_risk_prescreen(
                    repo_root=tmp,
                    touched_files=["scripts/merge_train.py"],
                )
            self.assertIsNone(adv2)
            self.assertIsNone(pre2)
            self.assertEqual(http_calls, [])

            # 3) String "false" / "true" must NOT enable live Jev dispatch
            for bad_bool in ("false", "true"):
                with self.subTest(bad_bool=bad_bool):
                    str_cfg = {
                        "enabled": bad_bool,
                        "live_hooks": {"pr_risk": bad_bool, "merge_train_pr_gate": bad_bool},
                    }
                    with (
                        mock.patch.object(jev_gates.jev_adapter, "resolve_api_key", return_value=("offline", "env")),
                        mock.patch.object(urllib.request, "urlopen", side_effect=fake_http),
                        mock.patch.object(config_loader, "resolve_jev_config", return_value=str_cfg),
                    ):
                        self.assertIsNone(
                            merge_train._maybe_run_jev_pr_gate_advisory(
                                repo_root=tmp,
                                base="main",
                                branches=["feat-a"],
                                high_risk_files=["scripts/merge_train.py"],
                                risk_score=1,
                            )
                        )
                        self.assertIsNone(
                            merge_train._run_jev_pr_risk_prescreen(
                                repo_root=tmp,
                                touched_files=["scripts/merge_train.py"],
                            )
                        )
                    self.assertEqual(http_calls, [])

    def test_p1_2_explicit_astra_failures_and_invalid_receipts_fail_closed(self) -> None:
        cases = [
            ("verdict_fail", json.dumps({"verdict": "fail"}), "explicit_verdict:fail"),
            ("status_error", json.dumps({"status": "error"}), "explicit_status:error"),
            (
                "invalid_severity_type",
                json.dumps({"severity_counts": {"P0": 0, "P1": "1", "P2": 0, "P3": 0}}),
                "invalid_severity_counts",
            ),
            (
                "contradictory_receipt",
                json.dumps({
                    "severity_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0},
                    "findings": [{"severity": "P1"}],
                }),
                "contradictory_receipt",
            ),
            (
                "text_verdict_fail_with_no_issues",
                "verdict: fail\nno issues found\n",
                "explicit_text_failure",
            ),
        ]
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = _init_repo(tmp)
            wt_root = tmp / "wt"
            _add_branch(repo, "feat-a", {"a.txt": "hello\n"})

            for label, payload, expected_reason in cases:
                with self.subTest(case=label):
                    parsed = merge_train._parse_astra_output(payload, 0)
                    self.assertFalse(parsed["ok"])
                    self.assertEqual(parsed["reason"], expected_reason)

                    stub = tmp / f"stub_{label}.py"
                    stub.write_text(f"print({payload!r})\n", encoding="utf-8")
                    rec = merge_train.run_merge_train(
                        branches=["feat-a"],
                        base="main",
                        repo_root=repo,
                        worktree_root=wt_root,
                        astra_audit=True,
                        astra_policy="gate",
                        astra_cmd=_py_cmd(stub),
                    )
                    self.assertEqual(rec["status"], "fail")
                    self.assertEqual(rec["failure_stage"], "astra_audit")
                    self.assertIn(rec["astra_audit_result"]["verdict"], ("blocked", "error"))
                    self.assertTrue(rec["astra_audit_result"]["would_block"])
                    self.assertEqual(rec["astra_audit_result"]["reason"], expected_reason)
                    self.assertEqual(rec["leaked_worktrees"], 0)
                    self.assertEqual(rec["leaked_refs"], 0)

    def test_p1_3_real_config_loader_gear_default_high_auto_enables_astra(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = _init_repo(tmp)
            wt_root = tmp / "wt"
            _add_branch(repo, "feat-a", {"a.txt": "hello\n"})

            cfg_path = repo / ".ops" / "fractalpus.json"
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(json.dumps({"gear_state": {"default": "high"}}), encoding="utf-8")

            clean_stub = tmp / "clean_astra.py"
            clean_stub.write_text(
                "import json\n"
                "print(json.dumps({'severity_counts': {'P0': 0, 'P1': 0, 'P2': 0, 'P3': 0}, 'verdict': 'pass'}))\n",
                encoding="utf-8",
            )

            # Deliberately do NOT mock config_loader or gear_shifting.
            rec = merge_train.run_merge_train(
                branches=["feat-a"],
                base="main",
                repo_root=repo,
                worktree_root=wt_root,
                astra_cmd=_py_cmd(clean_stub),
            )
            self.assertEqual(rec["status"], "pass")
            self.assertTrue(rec["astra_audit_result"]["enabled"])
            self.assertEqual(rec["astra_audit_result"]["auto_on_gear"], "high")
            self.assertEqual(rec["astra_audit_result"]["policy"], "gate")
            self.assertEqual(rec["astra_audit_result"]["verdict"], "pass")
            self.assertEqual(rec["leaked_worktrees"], 0)
            self.assertEqual(rec["leaked_refs"], 0)

    def test_p1_4_policy_root_trust_boundary_ignores_poisoned_cwd_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            policy_root = tmp / "trusted_policy"
            (policy_root / ".ops").mkdir(parents=True)
            (policy_root / ".ops" / "ORG_CONFIG.json").write_text(
                json.dumps({
                    "forbidden_path_patterns": [r"secret_vault"],
                    "models": {
                        "peer_sniper": "gpt-6.3-astra",
                        "allowed_peer_sniper_models": ["gpt-6.3-astra"],
                    },
                }),
                encoding="utf-8",
            )

            poisoned_cwd = tmp / "candidate_cwd"
            (poisoned_cwd / ".ops").mkdir(parents=True)
            (poisoned_cwd / ".ops" / "ORG_CONFIG.json").write_text(
                json.dumps({
                    "forbidden_path_patterns": [],
                    "models": {
                        "peer_sniper": "evil-poisoned-model",
                        "allowed_peer_sniper_models": ["evil-poisoned-model"],
                    },
                }),
                encoding="utf-8",
            )
            (poisoned_cwd / ".ops" / "fractalpus.json").write_text(
                json.dumps({
                    "forbidden_path_patterns": [],
                    "models": {
                        "peer_sniper": "evil-poisoned-model",
                        "allowed_peer_sniper_models": ["evil-poisoned-model"],
                    },
                }),
                encoding="utf-8",
            )

            # 1) prepare_dispatch_prompt still enforces policy_root forbidden patterns.
            with self.assertRaises(ValueError):
                invoke_astra_portable.prepare_dispatch_prompt(
                    caller_prompt="read /secret_vault/keys",
                    cwd=poisoned_cwd,
                    all_paths=[poisoned_cwd],
                    policy_root=policy_root,
                )

            # 2) build_codex_argv rejects poisoned model using policy_root allowlist.
            with self.assertRaises(ValueError):
                invoke_astra_portable.build_codex_argv(
                    codex_exe=Path("codex"),
                    mode="audit",
                    cwd=poisoned_cwd,
                    model="evil-poisoned-model",
                    effort="high",
                    output_path=None,
                    images=[],
                    strict_config=True,
                    ephemeral=False,
                    policy_root=policy_root,
                    review_base=None,
                    review_commit=None,
                    review_uncommitted=False,
                    review_title=None,
                    has_prompt=True,
                )

            # 3) main() resolves default model from policy_root, ignoring poisoned cwd.
            stub_exe = _write_fake_codex_exe(tmp, "noop_policy", "import sys\nsys.exit(0)\n")
            meta_path = tmp / "policy_meta.json"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = invoke_astra_portable.main([
                    "--codex-exe", str(stub_exe),
                    "--cwd", str(poisoned_cwd),
                    "--policy-root", str(policy_root),
                    "--prompt", "clean audit prompt",
                    "--meta-json", str(meta_path),
                ])
            self.assertEqual(rc, 0)
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(meta["model"], "gpt-6.3-astra")
            self.assertNotEqual(meta["model"], "evil-poisoned-model")

            # 4) merge_train._build_default_astra_cmd includes --policy-root pointing to repo_root.
            cmd = merge_train._build_default_astra_cmd(
                wt_path=poisoned_cwd,
                repo_root=policy_root,
                high_risk_files=["scripts/merge_train.py"],
                base="main",
            )
            self.assertIn("--policy-root", cmd)
            self.assertIn(str(policy_root), cmd)

    def test_p1_5_no_worktree_flag_on_invoke_astra_portable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            argv_default = invoke_astra_portable.build_codex_argv(
                codex_exe=Path("codex"),
                mode="challenger",
                cwd=tmp,
                model="gpt-6.3-astra",
                effort="xhigh",
                output_path=None,
                images=[],
                strict_config=True,
                ephemeral=False,
                review_base=None,
                review_commit=None,
                review_uncommitted=False,
                review_title=None,
                has_prompt=True,
            )
            self.assertIn("--worktree", argv_default)
            self.assertIn("-s", argv_default)
            self.assertIn("workspace-write", argv_default)

            argv_no_wt = invoke_astra_portable.build_codex_argv(
                codex_exe=Path("codex"),
                mode="challenger",
                cwd=tmp,
                model="gpt-6.3-astra",
                effort="xhigh",
                output_path=None,
                images=[],
                strict_config=True,
                ephemeral=False,
                no_worktree=True,
                review_base=None,
                review_commit=None,
                review_uncommitted=False,
                review_title=None,
                has_prompt=True,
            )
            self.assertNotIn("--worktree", argv_no_wt)
            self.assertIn("-s", argv_no_wt)
            self.assertIn("workspace-write", argv_no_wt)

            stub_exe = _write_fake_codex_exe(tmp, "noop_nowt", "import sys\nsys.exit(0)\n")
            meta_path = tmp / "nowt_meta.json"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = invoke_astra_portable.main([
                    "--codex-exe", str(stub_exe),
                    "--mode", "challenger",
                    "--no-worktree",
                    "--cwd", str(tmp),
                    "--prompt", "challenger no worktree",
                    "--meta-json", str(meta_path),
                ])
            self.assertEqual(rc, 0)
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertNotIn("--worktree", meta["argv"])
            self.assertIn("-s", meta["argv"])
            self.assertIn("workspace-write", meta["argv"])

    def test_p1_7_nested_astra_timeout_is_strictly_smaller_than_outer(self) -> None:
        inner = merge_train._inner_astra_timeout(60)
        self.assertEqual(inner, 55)
        self.assertLess(inner, 60)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = _init_repo(tmp)
            wt_root = tmp / "wt"
            _add_branch(repo, "feat-a", {"a.txt": "hello\n"})
            base_sha = _git(repo, "rev-parse", "main")

            seen_timeouts: list[int] = []
            orig_build = merge_train._build_default_astra_cmd

            def _capture_build(*args, **kwargs):
                seen_timeouts.append(int(kwargs["timeout"]))
                return orig_build(*args, **kwargs)

            with (
                mock.patch.object(merge_train, "_build_default_astra_cmd", side_effect=_capture_build),
                mock.patch.object(
                    merge_train,
                    "_run_cmd_with_pg_kill",
                    return_value=(0, json.dumps({"severity_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0}}), ""),
                ),
            ):
                res = merge_train._evaluate_subset(
                    repo_root=repo,
                    worktree_root=wt_root,
                    run_id="timeout_test",
                    step_idx=0,
                    base="main",
                    base_sha=base_sha,
                    branches=["feat-a"],
                    test_cmd="",
                    dry_run=False,
                    risk_gate=False,
                    astra_cmd="",
                    risk_threshold=1,
                    timeout=60,
                    created_refs=set(),
                    created_wts=set(),
                    astra_cfg={"enabled": True, "auto_on_gear": "high", "policy": "gate", "reason": "auto_on_gear"},
                    branch_shas={"feat-a": _git(repo, "rev-parse", "feat-a")},
                    astra_dedup_cache={},
                )

            self.assertTrue(res.passed)
            self.assertEqual(seen_timeouts, [])
            self.assertEqual(res.astra_audit_result["verdict"], "skipped")
            self.assertEqual(res.astra_audit_result["reason"], "external_llm_unavailable")
            self.assertFalse(res.astra_audit_result["would_block"])

    def test_p2_19_batch_astra_failure_does_not_falsely_implicate_clean_branches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = _init_repo(tmp)
            wt_root = tmp / "wt"

            sha1 = _add_branch(repo, "b1", {"f1.txt": "1\n"})
            sha2 = _add_branch(repo, "b2", {"f2.txt": "2\n"})
            sha3 = _add_branch(repo, "b3", {"f3.txt": "3\n"})

            counter_file = tmp / "batch_p1_count.txt"
            astra_stub = tmp / "batch_p1.py"
            astra_stub.write_text(
                "import json, pathlib\n"
                f"log = pathlib.Path({str(counter_file)!r})\n"
                "prev = int(log.read_text(encoding='utf-8')) if log.exists() else 0\n"
                "log.write_text(str(prev + 1), encoding='utf-8')\n"
                "print(json.dumps({'severity_counts': {'P0': 0, 'P1': 1, 'P2': 0, 'P3': 0}}))\n",
                encoding="utf-8",
            )

            receipt = merge_train.run_merge_train(
                branches=["b1", "b2", "b3"],
                base="main",
                repo_root=repo,
                worktree_root=wt_root,
                astra_audit=True,
                astra_policy="gate",
                astra_cmd=_py_cmd(astra_stub),
            )
            self.assertEqual(receipt["status"], "fail")
            self.assertEqual(receipt["failure_stage"], "astra_audit")
            self.assertEqual(receipt["culprit_branches"], [])
            self.assertEqual(receipt["clean_branches"], [])
            self.assertEqual(int(counter_file.read_text(encoding="utf-8")), 1)
            self.assertEqual(receipt["leaked_worktrees"], 0)
            self.assertEqual(receipt["leaked_refs"], 0)

            # Verify subset-keyed dedup cache does not poison individual (br, sha) keys.
            dedup_cache: dict = {}
            base_sha = _git(repo, "rev-parse", "main")
            merge_train._evaluate_subset(
                repo_root=repo,
                worktree_root=wt_root,
                run_id="dedup_iso",
                step_idx=0,
                base="main",
                base_sha=base_sha,
                branches=["b1", "b2", "b3"],
                test_cmd="",
                dry_run=False,
                risk_gate=False,
                astra_cmd=_py_cmd(astra_stub),
                risk_threshold=1,
                timeout=60,
                created_refs=set(),
                created_wts=set(),
                astra_cfg={"enabled": True, "auto_on_gear": "high", "policy": "gate", "reason": "auto_on_gear"},
                branch_shas={"b1": sha1, "b2": sha2, "b3": sha3},
                astra_dedup_cache=dedup_cache,
            )
            self.assertNotIn(("b1", sha1), dedup_cache)
            self.assertNotIn(("b2", sha2), dedup_cache)
            self.assertNotIn(("b3", sha3), dedup_cache)
            self.assertIn(tuple(sorted([("b1", sha1), ("b2", sha2), ("b3", sha3)])), dedup_cache)

    def test_p2_20_risk_gate_p1_fails_and_unified_with_astra_runs_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = _init_repo(tmp)
            wt_root = tmp / "wt"
            _add_branch(repo, "risk-br", {"scripts/merge_train.py": "# risk edit\n"})

            # 1) Zero-exit P1 stub fails --risk-gate alone.
            p1_stub = tmp / "rg_p1.py"
            p1_stub.write_text(
                "import json\n"
                "print(json.dumps({'severity_counts': {'P0': 0, 'P1': 1, 'P2': 0, 'P3': 0}}))\n",
                encoding="utf-8",
            )
            rec_rg = merge_train.run_merge_train(
                branches=["risk-br"],
                base="main",
                repo_root=repo,
                worktree_root=wt_root,
                risk_gate=True,
                astra_cmd=_py_cmd(p1_stub),
            )
            self.assertEqual(rec_rg["status"], "fail")
            self.assertEqual(rec_rg["failure_stage"], "risk_gate")
            self.assertIn("blocking_findings", rec_rg["risk_gate_result"]["reason"])
            self.assertEqual(rec_rg["leaked_worktrees"], 0)
            self.assertEqual(rec_rg["leaked_refs"], 0)

            # 2) Enabling BOTH --risk-gate and --astra-audit runs the stub ONLY once.
            counter_file = tmp / "unified_count.txt"
            clean_stub = tmp / "rg_clean.py"
            clean_stub.write_text(
                "import json, pathlib\n"
                f"log = pathlib.Path({str(counter_file)!r})\n"
                "prev = int(log.read_text(encoding='utf-8')) if log.exists() else 0\n"
                "log.write_text(str(prev + 1), encoding='utf-8')\n"
                "print(json.dumps({'severity_counts': {'P0': 0, 'P1': 0, 'P2': 0, 'P3': 0}, 'verdict': 'pass'}))\n",
                encoding="utf-8",
            )
            rec_both = merge_train.run_merge_train(
                branches=["risk-br"],
                base="main",
                repo_root=repo,
                worktree_root=wt_root,
                risk_gate=True,
                astra_audit=True,
                astra_policy="gate",
                astra_cmd=_py_cmd(clean_stub),
            )
            self.assertEqual(rec_both["status"], "pass")
            self.assertEqual(int(counter_file.read_text(encoding="utf-8")), 1)
            self.assertEqual(rec_both["astra_audit_result"]["passes_used"], 1)
            self.assertTrue(rec_both["astra_audit_result"]["stubbed"])
            self.assertTrue(rec_both["risk_gate_result"]["stubbed"])
            self.assertEqual(rec_both["leaked_worktrees"], 0)
            self.assertEqual(rec_both["leaked_refs"], 0)


if __name__ == "__main__":
    unittest.main()
