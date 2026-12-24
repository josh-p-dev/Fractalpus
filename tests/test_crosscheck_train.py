"""Tests for behavioral crosscheck integration in scripts/merge_train.py.

Covers Frozen Contract C.3 & M-WATCH.md merge-train integration:
1. CLI parsing for --crosscheck, --crosscheck-policy {advisory,gate}, --crosscheck-cmd.
2. Receipt schema: crosscheck_result present while all existing keys remain unchanged.
3. --crosscheck-policy advisory: non-clean verdicts record in receipt and do NOT fail the train.
4. --crosscheck-policy gate (CONSUMER GATE):
   - no_interaction_in_probes -> passes train (status == "pass", rc == 0).
   - interaction_found, branch_already_broken, inconclusive_merge_conflict,
     inconclusive_env_error -> FAILS train (failure_stage == "behavioral_crosscheck", rc == 1).
5. Config-gated live Jev PR gate hook (jev.live_hooks.merge_train_pr_gate):
   off by default, requires W105-J (compute_judgment_cache_key) AND is_configured(),
   strictly fail-open and advisory (never bypasses deterministic test/crosscheck failure).
6. End-to-end synthetic trace: watch -> crosscheck -> failed candidate -> repair -> fresh verified wake.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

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

NON_CLEAN_VERDICTS = (
    "interaction_found",
    "branch_already_broken",
    "inconclusive_merge_conflict",
    "inconclusive_env_error",
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@local", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )


_TEMPLATE_REPO_TMP: tempfile.TemporaryDirectory[str] | None = None
_TEMPLATE_REPO_PATH: Path | None = None


def _get_template_repo() -> Path:
    global _TEMPLATE_REPO_TMP, _TEMPLATE_REPO_PATH
    if _TEMPLATE_REPO_PATH is not None and _TEMPLATE_REPO_PATH.exists():
        return _TEMPLATE_REPO_PATH
    _TEMPLATE_REPO_TMP = tempfile.TemporaryDirectory()
    _TEMPLATE_REPO_PATH = _make_temp_repo_with_two_branches(Path(_TEMPLATE_REPO_TMP.name))
    return _TEMPLATE_REPO_PATH


def _copy_template_repo(tmp_dir: Path) -> Path:
    repo = tmp_dir / "repo"
    shutil.copytree(_get_template_repo(), repo)
    return repo


def tearDownModule() -> None:
    global _TEMPLATE_REPO_TMP, _TEMPLATE_REPO_PATH
    if _TEMPLATE_REPO_TMP is not None:
        _TEMPLATE_REPO_TMP.cleanup()
        _TEMPLATE_REPO_TMP = None
        _TEMPLATE_REPO_PATH = None


def _make_temp_repo_with_two_branches(tmp_dir: Path) -> Path:
    repo = tmp_dir / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "base.txt")
    _git(repo, "commit", "-m", "init")

    _git(repo, "checkout", "-b", "feat-a")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-m", "feat a")

    _git(repo, "checkout", "main")
    _git(repo, "checkout", "-b", "feat-b")
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    _git(repo, "add", "b.txt")
    _git(repo, "commit", "-m", "feat b")

    _git(repo, "checkout", "main")
    return repo


def _fake_crosscheck_module(verdict: str, *, extra: dict | None = None) -> types.ModuleType:
    mod = types.ModuleType("behavioral_crosscheck")

    class ProbeSpec:
        def __init__(self, probe_id: str, contract: str, cmd: str, timeout_s: int = 300):
            self.probe_id = probe_id
            self.contract = contract
            self.cmd = cmd
            self.timeout_s = timeout_s

    def run_crosscheck(**kwargs):
        payload = {"verdict": verdict, "probes_coverage": {"total": 1, "executed": 1, "skipped": 0}}
        if extra:
            payload.update(extra)
        return payload

    mod.ProbeSpec = ProbeSpec  # type: ignore[attr-defined]
    mod.run_crosscheck = run_crosscheck  # type: ignore[attr-defined]
    return mod


class TestCrosscheckCliParsing(unittest.TestCase):
    def test_defaults(self) -> None:
        parser = merge_train.build_parser()
        args = parser.parse_args(["run", "--branches", "a", "b"])
        self.assertIsNone(args.crosscheck)
        self.assertIsNone(args.crosscheck_policy)
        self.assertIsNone(args.crosscheck_cmd)
        no_cc_args = parser.parse_args(["run", "--branches", "a", "b", "--no-crosscheck"])
        self.assertIs(no_cc_args.crosscheck, False)

    def test_explicit_flags(self) -> None:
        parser = merge_train.build_parser()
        args = parser.parse_args([
            "run",
            "--branches", "a", "b",
            "--crosscheck",
            "--crosscheck-policy", "gate",
            "--crosscheck-cmd", "python -c pass",
        ])
        self.assertTrue(args.crosscheck)
        self.assertEqual(args.crosscheck_policy, "gate")
        self.assertEqual(args.crosscheck_cmd, "python -c pass")

    def test_invalid_policy_rejected(self) -> None:
        parser = merge_train.build_parser()
        with self.assertRaises(SystemExit) as ctx:
            parser.parse_args([
                "run",
                "--branches", "a", "b",
                "--crosscheck-policy", "invalid",
            ])
        self.assertEqual(ctx.exception.code, 2)


class TestCrosscheckReceiptAndPolicies(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.repo = _copy_template_repo(self.tmp_path)
        self.wt_root = self.tmp_path / "wt"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_receipt_preserves_existing_keys_and_has_crosscheck_result(self) -> None:
        fake_mod = _fake_crosscheck_module("no_interaction_in_probes")
        with mock.patch.dict(sys.modules, {"behavioral_crosscheck": fake_mod}):
            receipt = merge_train.run_merge_train(
                branches=["feat-a", "feat-b"],
                base="main",
                test_cmd="",
                repo_root=self.repo,
                worktree_root=self.wt_root,
            )
        self.assertTrue(EXPECTED_BASE_RECEIPT_KEYS.issubset(receipt.keys()))
        self.assertEqual(receipt["status"], "pass")
        self.assertIsInstance(receipt["crosscheck_result"], dict)
        self.assertIs(receipt["crosscheck_result"]["enabled"], True)
        self.assertEqual(receipt["crosscheck_result"]["policy"], "gate_p0")

        receipt_opt_out = merge_train.run_merge_train(
            branches=["feat-a", "feat-b"],
            base="main",
            test_cmd="",
            repo_root=self.repo,
            worktree_root=self.wt_root,
            crosscheck=False,
        )
        self.assertTrue(EXPECTED_BASE_RECEIPT_KEYS.issubset(receipt_opt_out.keys()))
        self.assertEqual(receipt_opt_out["status"], "pass")
        self.assertIsInstance(receipt_opt_out["crosscheck_result"], dict)
        self.assertIs(receipt_opt_out["crosscheck_result"]["enabled"], False)
        self.assertEqual(receipt_opt_out["crosscheck_result"]["verdict"], "skipped")

    def test_advisory_policy_never_fails_on_non_clean_verdicts(self) -> None:
        for verdict in NON_CLEAN_VERDICTS:
            with self.subTest(verdict=verdict):
                fake_mod = _fake_crosscheck_module(verdict)
                with mock.patch.dict(sys.modules, {"behavioral_crosscheck": fake_mod}):
                    receipt_path = self.tmp_path / f"advisory_{verdict}.json"
                    rc = merge_train.main([
                        "run",
                        "--branches", "feat-a", "feat-b",
                        "--base", "main",
                        "--test-cmd", "",
                        "--repo-root", str(self.repo),
                        "--worktree-root", str(self.wt_root),
                        "--crosscheck",
                        "--crosscheck-policy", "advisory",
                        "--crosscheck-cmd", "python -c pass",
                        "--receipt-out", str(receipt_path),
                    ])
                self.assertEqual(rc, 0)
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                self.assertEqual(receipt["status"], "pass")
                self.assertIsNone(receipt["failure_stage"])
                self.assertTrue(receipt["crosscheck_result"]["enabled"])
                self.assertEqual(receipt["crosscheck_result"]["policy"], "advisory")
                self.assertEqual(receipt["crosscheck_result"]["verdict"], verdict)

    def test_gate_policy_passes_on_no_interaction_in_probes(self) -> None:
        fake_mod = _fake_crosscheck_module("no_interaction_in_probes")
        receipt_path = self.tmp_path / "gate_pass.json"
        with mock.patch.dict(sys.modules, {"behavioral_crosscheck": fake_mod}):
            rc = merge_train.main([
                "run",
                "--branches", "feat-a", "feat-b",
                "--base", "main",
                "--test-cmd", "",
                "--repo-root", str(self.repo),
                "--worktree-root", str(self.wt_root),
                "--crosscheck",
                "--crosscheck-policy", "gate",
                "--crosscheck-cmd", "python -c pass",
                "--receipt-out", str(receipt_path),
            ])
        self.assertEqual(rc, 0)
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(receipt["status"], "pass")
        self.assertIsNone(receipt["failure_stage"])
        self.assertEqual(receipt["crosscheck_result"]["verdict"], "no_interaction_in_probes")

    def test_gate_policy_fails_on_every_non_clean_verdict(self) -> None:
        for verdict in NON_CLEAN_VERDICTS:
            with self.subTest(verdict=verdict):
                fake_mod = _fake_crosscheck_module(verdict)
                receipt_path = self.tmp_path / f"gate_{verdict}.json"
                with mock.patch.dict(sys.modules, {"behavioral_crosscheck": fake_mod}):
                    rc = merge_train.main([
                        "run",
                        "--branches", "feat-a", "feat-b",
                        "--base", "main",
                        "--test-cmd", "",
                        "--repo-root", str(self.repo),
                        "--worktree-root", str(self.wt_root),
                        "--crosscheck",
                        "--crosscheck-policy", "gate",
                        "--crosscheck-cmd", "python -c pass",
                        "--receipt-out", str(receipt_path),
                    ])
                self.assertEqual(rc, 1)
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                self.assertEqual(receipt["status"], "fail")
                self.assertEqual(receipt["failure_stage"], "behavioral_crosscheck")
                self.assertEqual(receipt["crosscheck_result"]["verdict"], verdict)


class TestJevPrGateAdvisoryHook(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.repo = _copy_template_repo(self.tmp_path)
        self.wt_root = self.tmp_path / "wt"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_config_loader(self, enabled: bool) -> types.ModuleType:
        mod = types.ModuleType("config_loader")

        def resolve_jev_config(cwd=None):
            return {"live_hooks": {"merge_train_pr_gate": enabled}}

        mod.resolve_jev_config = resolve_jev_config  # type: ignore[attr-defined]
        return mod

    def _make_jev_adapter(self, *, has_cache_key: bool, configured: bool) -> types.ModuleType:
        mod = types.ModuleType("jev_adapter")
        if has_cache_key:
            mod.compute_judgment_cache_key = lambda *a, **kw: "cache-key"  # type: ignore[attr-defined]
        mod.is_configured = lambda: configured  # type: ignore[attr-defined]
        return mod

    def _make_jev_gates(self, result=None, *, raises: Exception | None = None) -> types.ModuleType:
        mod = types.ModuleType("jev_gates")

        def evaluate_pr_gate(**kwargs):
            if raises is not None:
                raise raises
            return result

        mod.evaluate_pr_gate = evaluate_pr_gate  # type: ignore[attr-defined]
        return mod

    def test_off_by_default(self) -> None:
        gates_mod = mock.Mock()
        with mock.patch.dict(sys.modules, {
            "config_loader": self._make_config_loader(False),
            "jev_adapter": self._make_jev_adapter(has_cache_key=True, configured=True),
            "jev_gates": gates_mod,
        }):
            out = merge_train._maybe_run_jev_pr_gate_advisory(
                repo_root=self.repo,
                base="main",
                branches=["feat-a", "feat-b"],
                high_risk_files=[],
                risk_score=0,
            )
        self.assertIsNone(out)
        gates_mod.evaluate_pr_gate.assert_not_called()

    def test_requires_w105j_cache_key_and_is_configured(self) -> None:
        gates_mod = self._make_jev_gates({"verdict": "ok"})
        with mock.patch.dict(sys.modules, {
            "config_loader": self._make_config_loader(True),
            "jev_adapter": self._make_jev_adapter(has_cache_key=False, configured=True),
            "jev_gates": gates_mod,
        }):
            out_no_key = merge_train._maybe_run_jev_pr_gate_advisory(
                repo_root=self.repo,
                base="main",
                branches=["feat-a", "feat-b"],
                high_risk_files=[],
                risk_score=0,
            )
        self.assertIsNone(out_no_key)

        with mock.patch.dict(sys.modules, {
            "config_loader": self._make_config_loader(True),
            "jev_adapter": self._make_jev_adapter(has_cache_key=True, configured=False),
            "jev_gates": gates_mod,
        }):
            out_unconfigured = merge_train._maybe_run_jev_pr_gate_advisory(
                repo_root=self.repo,
                base="main",
                branches=["feat-a", "feat-b"],
                high_risk_files=[],
                risk_score=0,
            )
        self.assertIsNone(out_unconfigured)

    def test_fail_open_on_exception_and_never_bypasses_deterministic_failure(self) -> None:
        with mock.patch.dict(sys.modules, {
            "config_loader": self._make_config_loader(True),
            "jev_adapter": self._make_jev_adapter(has_cache_key=True, configured=True),
            "jev_gates": self._make_jev_gates(raises=RuntimeError("boom")),
        }):
            out = merge_train._maybe_run_jev_pr_gate_advisory(
                repo_root=self.repo,
                base="main",
                branches=["feat-a", "feat-b"],
                high_risk_files=[],
                risk_score=0,
            )
        self.assertIsNone(out)

        # Even if advisory returns "approve", a deterministic crosscheck gate failure still fails.
        with mock.patch.dict(sys.modules, {
            "config_loader": self._make_config_loader(True),
            "jev_adapter": self._make_jev_adapter(has_cache_key=True, configured=True),
            "jev_gates": self._make_jev_gates({"verdict": "approve", "advisory": True}),
            "behavioral_crosscheck": _fake_crosscheck_module("interaction_found"),
        }):
            receipt = merge_train.run_merge_train(
                branches=["feat-a", "feat-b"],
                base="main",
                test_cmd="",
                repo_root=self.repo,
                worktree_root=self.wt_root,
                crosscheck=True,
                crosscheck_policy="gate",
                crosscheck_cmd="python -c pass",
            )
        self.assertEqual(receipt["status"], "fail")
        self.assertEqual(receipt["failure_stage"], "behavioral_crosscheck")
        self.assertEqual(
            receipt["risk_gate_result"].get("jev_advisory"),
            {"verdict": "approve", "advisory": True},
        )


class TestEndToEndSyntheticTrace(unittest.TestCase):
    """watch -> crosscheck -> failed candidate -> repair -> fresh verified wake."""

    def test_watch_crosscheck_fail_repair_verified_wake(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = _copy_template_repo(tmp_path)
            wt_root = tmp_path / "wt"

            # 1. Watch detects pending candidate branches.
            watch_event = {"event": "candidate_ready", "branches": ["feat-a", "feat-b"], "wake": "pending"}

            # 2. Crosscheck gate catches an interaction -> failed candidate.
            with mock.patch.dict(sys.modules, {
                "behavioral_crosscheck": _fake_crosscheck_module("interaction_found"),
            }):
                failed_receipt = merge_train.run_merge_train(
                    branches=watch_event["branches"],
                    base="main",
                    test_cmd="",
                    repo_root=repo,
                    worktree_root=wt_root,
                    crosscheck=True,
                    crosscheck_policy="gate",
                    crosscheck_cmd="python -c pass",
                )
            self.assertEqual(failed_receipt["status"], "fail")
            self.assertEqual(failed_receipt["failure_stage"], "behavioral_crosscheck")

            # 3. Repair commit applied to feat-b.
            _git(repo, "checkout", "feat-b")
            (repo / "b.txt").write_text("b repaired\n", encoding="utf-8")
            _git(repo, "add", "b.txt")
            _git(repo, "commit", "-m", "repair feat b")
            _git(repo, "checkout", "main")

            # 4. Fresh verified wake re-runs merge train with clean crosscheck verdict.
            with mock.patch.dict(sys.modules, {
                "behavioral_crosscheck": _fake_crosscheck_module("no_interaction_in_probes"),
            }):
                verified_receipt = merge_train.run_merge_train(
                    branches=watch_event["branches"],
                    base="main",
                    test_cmd="",
                    repo_root=repo,
                    worktree_root=wt_root,
                    crosscheck=True,
                    crosscheck_policy="gate",
                    crosscheck_cmd="python -c pass",
                )
            self.assertEqual(verified_receipt["status"], "pass")
            self.assertIsNone(verified_receipt["failure_stage"])
            self.assertEqual(verified_receipt["crosscheck_result"]["verdict"], "no_interaction_in_probes")
            self.assertEqual(verified_receipt["leaked_worktrees"], 0)
            self.assertEqual(verified_receipt["leaked_refs"], 0)


if __name__ == "__main__":
    unittest.main()
