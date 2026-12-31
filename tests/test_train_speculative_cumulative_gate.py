"""Real-git-repo behavioral tests for the speculative pre-merge cumulative integration gate."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from fractalpus.merge_train_cells.speculative_merge_tree import (
    run_speculative_cumulative_gate,
    synthesize_cumulative_merge_tree,
    verify_cumulative_tree,
)
from fractalpus.merge_train_cells.train_runner import run_merge_train
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_FAST_VERIFY_ARGV = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"]
_FAST_VERIFY_CMD = f'"{sys.executable}" -m unittest discover -s tests -q'


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        **windows_silent_subprocess_kwargs(),
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "test-user")
    _git(repo, "config", "user.email", "test@local")
    (repo / "pkg").mkdir()
    (repo / "tests").mkdir()
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "api.py").write_text(
        "def compute(x):\n    return x + 1\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_api.py").write_text(
        "import unittest\nfrom pkg.api import compute\n\n\n"
        "class TestApi(unittest.TestCase):\n"
        "    def test_compute(self):\n"
        "        self.assertEqual(compute(5), 6)\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")
    return repo


def _commit_on_branch(repo: Path, base: str, branch: str, files: dict[str, str], msg: str) -> None:
    _git(repo, "checkout", "-B", branch, base)
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", msg)
    _git(repo, "checkout", base)


def test_cross_pr_contract_regression_zero_file_overlap(tmp_path: Path) -> None:
    """PR A changes signature, PR B calls old signature in disjoint file, PR C is clean."""
    repo = _init_repo(tmp_path)

    _commit_on_branch(
        repo,
        "main",
        "pr_a",
        {
            "pkg/api.py": "def compute(x, *, scale):\n    return x * scale\n",
            "tests/test_api.py": (
                "import unittest\nfrom pkg.api import compute\n\n\n"
                "class TestApi(unittest.TestCase):\n"
                "    def test_compute(self):\n"
                "        self.assertEqual(compute(5, scale=2), 10)\n"
            ),
        },
        "pr_a: require keyword scale",
    )
    _commit_on_branch(
        repo,
        "main",
        "pr_b",
        {
            "pkg/consumer_b.py": (
                "from pkg.api import compute\n\n\n"
                "def run_b():\n    return compute(5)\n"
            ),
            "tests/test_consumer_b.py": (
                "import unittest\nfrom pkg.consumer_b import run_b\n\n\n"
                "class TestConsumerB(unittest.TestCase):\n"
                "    def test_run_b(self):\n"
                "        self.assertEqual(run_b(), 6)\n"
            ),
        },
        "pr_b: consumer calling old signature",
    )
    _commit_on_branch(
        repo,
        "main",
        "pr_c",
        {
            "pkg/feature_c.py": "def helper_c():\n    return 42\n",
            "tests/test_feature_c.py": (
                "import unittest\nfrom pkg.feature_c import helper_c\n\n\n"
                "class TestFeatureC(unittest.TestCase):\n"
                "    def test_helper_c(self):\n"
                "        self.assertEqual(helper_c(), 42)\n"
            ),
        },
        "pr_c: independent feature",
    )

    # Each branch passes alone against main.
    for branch in ("pr_a", "pr_b", "pr_c"):
        alone = verify_cumulative_tree(repo, "main", [branch], verify_cmd=_FAST_VERIFY_ARGV)
        assert alone.ok, f"{branch} should pass alone: {alone.stdout_tail} {alone.stderr_tail}"

    # Textual merge tree across all three is completely conflict-free.
    mt = synthesize_cumulative_merge_tree(repo, "main", ["pr_a", "pr_b", "pr_c"])
    assert mt.ok is True
    assert mt.conflict_files == []
    assert mt.tree_oid
    assert mt.commit_oid

    # Speculative cumulative gate catches the TypeError, quarantines pr_b, keeps pr_a + pr_c.
    gate = run_speculative_cumulative_gate(
        repo,
        "main",
        ["pr_a", "pr_b", "pr_c"],
        verify_cmd=_FAST_VERIFY_ARGV,
    )
    assert gate.ok is False
    assert gate.quarantined_prs == ["pr_b"]
    assert gate.clean_prs == ["pr_a", "pr_c"]
    assert gate.verified_tree_oid
    assert gate.verified_commit_oid
    assert gate.failure_stage == "verify_cmd"
    assert "TypeError" in gate.quarantine_diagnostics["pr_b"]["stderr_tail"]
    assert gate.leaked_worktrees == 0
    assert gate.leaked_refs == 0
    assert _git(repo, "status", "--porcelain") == ""


def test_textual_merge_tree_conflict_quarantine(tmp_path: Path) -> None:
    """Same-line conflict on pkg/api.py is quarantined while innocent pr_c remains clean."""
    repo = _init_repo(tmp_path)

    _commit_on_branch(
        repo,
        "main",
        "pr_a",
        {"pkg/api.py": "def compute(x):\n    return x + 10\n"},
        "pr_a: change api return",
    )
    _commit_on_branch(
        repo,
        "main",
        "pr_b",
        {"pkg/api.py": "def compute(x):\n    return x + 20\n"},
        "pr_b: conflicting change api return",
    )
    _commit_on_branch(
        repo,
        "main",
        "pr_c",
        {
            "pkg/feature_c.py": "def ok_c():\n    return True\n",
            "tests/test_feature_c.py": (
                "import unittest\nfrom pkg.feature_c import ok_c\n\n\n"
                "class TestFeatureC(unittest.TestCase):\n"
                "    def test_ok_c(self):\n"
                "        self.assertTrue(ok_c())\n"
            ),
        },
        "pr_c: clean independent change",
    )

    gate = run_speculative_cumulative_gate(
        repo,
        "main",
        ["pr_a", "pr_b", "pr_c"],
        verify_cmd=lambda _p: (0, "", ""),
    )
    assert gate.ok is False
    assert gate.failure_stage == "merge_tree_conflict"
    assert gate.quarantined_prs == ["pr_b"]
    assert gate.clean_prs == ["pr_a", "pr_c"]
    assert "pkg/api.py" in gate.conflict_files
    assert gate.verified_tree_oid
    assert gate.leaked_worktrees == 0
    assert gate.leaked_refs == 0
    assert _git(repo, "status", "--porcelain") == ""


def test_clean_happy_path_is_o1(tmp_path: Path) -> None:
    """All-clean batch succeeds in one pass with bisect_steps == 0."""
    repo = _init_repo(tmp_path)

    _commit_on_branch(
        repo,
        "main",
        "pr_1",
        {"pkg/f1.py": "def f1():\n    return 1\n"},
        "pr_1",
    )
    _commit_on_branch(
        repo,
        "main",
        "pr_2",
        {"pkg/f2.py": "def f2():\n    return 2\n"},
        "pr_2",
    )
    _commit_on_branch(
        repo,
        "main",
        "pr_3",
        {"pkg/f3.py": "def f3():\n    return 3\n"},
        "pr_3",
    )

    gate = run_speculative_cumulative_gate(
        repo,
        "main",
        ["pr_1", "pr_2", "pr_3"],
        verify_cmd=_FAST_VERIFY_ARGV,
    )
    assert gate.ok is True
    assert gate.clean_prs == ["pr_1", "pr_2", "pr_3"]
    assert gate.quarantined_prs == []
    assert gate.bisect_steps == 0
    assert gate.bisect_trace == []
    assert gate.verified_tree_oid
    assert gate.verified_commit_oid
    assert gate.leaked_worktrees == 0
    assert gate.leaked_refs == 0
    assert _git(repo, "status", "--porcelain") == ""


def test_ologn_scaling_eight_branches_one_culprit(tmp_path: Path) -> None:
    """8 disjoint branches with 1 regressing branch isolates exact culprit in <= 5 bisect steps."""
    repo = _init_repo(tmp_path)

    branches: list[str] = []
    for idx in range(8):
        name = f"pr_{idx}"
        branches.append(name)
        if idx == 5:
            files = {
                f"pkg/mod_{idx}.py": "def val():\n    return 999\n",
                f"tests/test_mod_{idx}.py": (
                    f"import unittest\nfrom pkg.mod_{idx} import val\n\n\n"
                    f"class TestMod{idx}(unittest.TestCase):\n"
                    "    def test_val(self):\n"
                    "        self.assertEqual(val(), 0)\n"
                ),
            }
        else:
            files = {
                f"pkg/mod_{idx}.py": f"def val_{idx}():\n    return {idx}\n",
                f"tests/test_mod_{idx}.py": (
                    f"import unittest\nfrom pkg.mod_{idx} import val_{idx}\n\n\n"
                    f"class TestMod{idx}(unittest.TestCase):\n"
                    f"    def test_val_{idx}(self):\n"
                    f"        self.assertEqual(val_{idx}(), {idx})\n"
                ),
            }
        _commit_on_branch(repo, "main", name, files, f"add {name}")

    def _check_tree(tree_dir: Path) -> tuple[int, str, str]:
        mod5 = tree_dir / "pkg" / "mod_5.py"
        if mod5.exists() and "return 999" in mod5.read_text(encoding="utf-8"):
            return 1, "", "AssertionError: 999 != 0"
        return 0, "ok", ""

    gate = run_speculative_cumulative_gate(repo, "main", branches, verify_cmd=_check_tree)
    assert gate.ok is False
    assert gate.quarantined_prs == ["pr_5"]
    assert gate.clean_prs == [b for b in branches if b != "pr_5"]
    assert len(gate.clean_prs) == 7
    assert gate.bisect_steps <= 5
    assert gate.verified_tree_oid
    assert gate.leaked_worktrees == 0
    assert gate.leaked_refs == 0


def test_run_merge_train_speculative_gate_integration_and_compat(tmp_path: Path) -> None:
    """Verify run_merge_train pre-flight integration and default backward compatibility."""
    repo = _init_repo(tmp_path)
    ops_dir = tmp_path / "ops"

    _commit_on_branch(
        repo,
        "main",
        "pr_a",
        {
            "pkg/api.py": "def compute(x, *, scale):\n    return x * scale\n",
            "tests/test_api.py": (
                "import unittest\nfrom pkg.api import compute\n\n\n"
                "class TestApi(unittest.TestCase):\n"
                "    def test_compute(self):\n"
                "        self.assertEqual(compute(5, scale=2), 10)\n"
            ),
        },
        "pr_a: change signature",
    )
    _commit_on_branch(
        repo,
        "main",
        "pr_b",
        {
            "pkg/consumer_b.py": (
                "from pkg.api import compute\n\n\n"
                "def run_b():\n    return compute(5)\n"
            ),
            "tests/test_consumer_b.py": (
                "import unittest\nfrom pkg.consumer_b import run_b\n\n\n"
                "class TestConsumerB(unittest.TestCase):\n"
                "    def test_run_b(self):\n"
                "        self.assertEqual(run_b(), 6)\n"
            ),
        },
        "pr_b: old signature caller",
    )
    _commit_on_branch(
        repo,
        "main",
        "pr_c",
        {"pkg/feature_c.py": "def helper_c():\n    return 7\n"},
        "pr_c: clean",
    )

    # Pre-flight speculative cumulative gate catches and quarantines pr_b fast.
    receipt_on = run_merge_train(
        branches=["pr_a", "pr_b", "pr_c"],
        base="main",
        test_cmd=_FAST_VERIFY_CMD,
        repo_root=repo,
        ops_dir=ops_dir,
        crosscheck=False,
        speculative_cumulative_gate=True,
    )
    assert receipt_on["status"] == "fail"
    assert receipt_on["culprit_branches"] == ["pr_b"]
    assert receipt_on["clean_branches"] == ["pr_a", "pr_c"]
    assert receipt_on["speculative_cumulative_gate"]["ok"] is False
    assert receipt_on["speculative_cumulative_gate"]["quarantined_prs"] == ["pr_b"]
    assert receipt_on["leaked_worktrees"] == 0
    assert receipt_on["leaked_refs"] == 0

    # Default (speculative_cumulative_gate=False) skips speculative pre-flight for backward compat.
    receipt_off = run_merge_train(
        branches=["pr_c"],
        base="main",
        test_cmd=_FAST_VERIFY_CMD,
        repo_root=repo,
        ops_dir=ops_dir,
        crosscheck=False,
        speculative_cumulative_gate=False,
    )
    assert receipt_off["speculative_cumulative_gate"]["enabled"] is False
    assert receipt_off["speculative_cumulative_gate"]["status"] == "skipped"
    assert receipt_off["speculative_cumulative_gate"]["reason"] == "disabled"
    assert receipt_off["status"] == "pass"
