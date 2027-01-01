"""Adversarial falsification tests for DE-1 #8473 polyglot gauntlet harness."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from benchmarks.ouroboros_3arena import oss_arena
from benchmarks.ouroboros_3arena.polyglot_gauntlet_runner import (
    POLYGLOT_STACKS,
    PolyglotGauntletRunner,
    PolyglotTaskSpec,
    run_polyglot_gauntlet,
    verify_receipt_signature,
)


def _init_git_repo(repo_dir: Path, files: dict[str, str]) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        target = repo_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "de1-test@example.invalid"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "DE1 Test"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial fixture"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    rev = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    return rev.stdout.strip()


def test_paired_receipts_all_three_stacks_and_hmac(tmp_path: Path) -> None:
    secret = b"test-de1-hmac-secret"
    receipts_path = tmp_path / "receipts.jsonl"
    py_repo = tmp_path / "repos" / "py"
    ts_repo = tmp_path / "repos" / "ts"
    rs_repo = tmp_path / "repos" / "rs"

    py_sha = _init_git_repo(py_repo, {"test_ok.py": "def test_ok():\n    assert True\n"})
    ts_sha = _init_git_repo(ts_repo, {"worker.ts": "export const ok = true;\n"})
    rs_sha = _init_git_repo(rs_repo, {"lib.rs": "pub fn ok() -> bool { true }\n"})

    pass_cmd = (sys.executable, "-c", "import sys; sys.exit(0)")
    specs = [
        PolyglotTaskSpec(
            task_id="t_py",
            stack="python_uv",
            repo_url=str(py_repo),
            commit_sha=py_sha,
            test_command=pass_cmd,
            p0_executor=lambda _d, _s: {"tokens": 11},
            p1_executor=lambda _d, _s: {"tokens": 19},
        ),
        PolyglotTaskSpec(
            task_id="t_ts",
            stack="ts_cf_workers",
            repo_url=str(ts_repo),
            commit_sha=ts_sha,
            test_command=pass_cmd,
            p0_executor=lambda _d, _s: {"tokens": 20},
            p1_executor=lambda _d, _s: {"tokens": 30},
        ),
        PolyglotTaskSpec(
            task_id="t_rs",
            stack="rust_cargo",
            repo_url=str(rs_repo),
            commit_sha=rs_sha,
            test_command=pass_cmd,
            p0_executor=lambda _d, _s: {"tokens": 5},
            p1_executor=lambda _d, _s: {"tokens": 7},
        ),
    ]

    receipts = run_polyglot_gauntlet(
        specs,
        sandbox_root=tmp_path / "sandboxes",
        receipts_path=receipts_path,
        secret=secret,
        seed=7,
        which_fn=lambda _bin: sys.executable,
    )

    assert len(receipts) == 3
    expected_shas = {"t_py": py_sha, "t_ts": ts_sha, "t_rs": rs_sha}
    expected_stacks = {"t_py": "python_uv", "t_ts": "ts_cf_workers", "t_rs": "rust_cargo"}
    expected_tokens = {"t_py": 30, "t_ts": 50, "t_rs": 12}

    for r in receipts:
        assert r.status == "completed"
        assert r.stack == expected_stacks[r.task_id]
        assert r.commit_sha == expected_shas[r.task_id]
        assert r.p0_exit == 0
        assert r.p1_exit == 0
        assert r.p0_passed is True
        assert r.p1_passed is True
        assert r.passed is True
        assert r.wall_ms >= 0.0
        assert r.total_tokens == expected_tokens[r.task_id]
        assert verify_receipt_signature(r, secret) is True
        tampered = r.to_dict()
        tampered["total_tokens"] += 1
        assert verify_receipt_signature(tampered, secret) is False

    lines = receipts_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 3
    for line in lines:
        parsed = json.loads(line)
        assert verify_receipt_signature(parsed, secret) is True


def test_missing_toolchain_honesty_never_fabricates_win(tmp_path: Path) -> None:
    receipts_path = tmp_path / "missing.jsonl"
    repo_dir = tmp_path / "repos" / "missing"
    sha = _init_git_repo(repo_dir, {"README.md": "fixture\n"})

    specs = [
        PolyglotTaskSpec(
            task_id="missing_cargo",
            stack="rust_cargo",
            repo_url=str(repo_dir),
            commit_sha=sha,
        ),
        PolyglotTaskSpec(
            task_id="missing_node",
            stack="ts_cf_workers",
            repo_url=str(repo_dir),
            commit_sha=sha,
        ),
    ]

    def fake_which(binary: str) -> str | None:
        if binary in {"cargo", "node"}:
            return None
        return sys.executable

    runner = PolyglotGauntletRunner(
        receipts_path=receipts_path,
        which_fn=fake_which,
    )
    receipts = runner.run_all(specs)

    assert len(receipts) == 2
    assert receipts[0].missing_toolchain == "cargo"
    assert receipts[1].missing_toolchain == "node"
    for r in receipts:
        assert r.status == "skipped_missing_toolchain"
        assert r.passed is False
        assert r.p0_passed is False
        assert r.p1_passed is False
        assert r.p0_exit is None
        assert r.p1_exit is None


def test_adversarial_failing_tests_all_stacks(tmp_path: Path) -> None:
    fail_cmd = (sys.executable, "-c", "import sys; sys.exit(3)")
    repos = {}
    for stack in ("python_uv", "ts_cf_workers", "rust_cargo"):
        rdir = tmp_path / "fail_repos" / stack
        sha = _init_git_repo(rdir, {"fixture.txt": f"failing {stack}\n"})
        repos[stack] = (rdir, sha)

    specs = [
        PolyglotTaskSpec(
            task_id=f"fail_{stack}",
            stack=stack,
            repo_url=str(repos[stack][0]),
            commit_sha=repos[stack][1],
            test_command=fail_cmd,
        )
        for stack in POLYGLOT_STACKS
    ]

    receipts = run_polyglot_gauntlet(
        specs,
        sandbox_root=tmp_path / "fail_sandboxes",
        which_fn=lambda _bin: sys.executable,
    )
    assert len(receipts) == 3
    for r in receipts:
        assert r.status == "completed"
        assert r.p0_exit == 3
        assert r.p1_exit == 3
        assert r.p0_passed is False
        assert r.p1_passed is False
        assert r.passed is False


def test_randomized_trial_order_and_isolated_same_sha(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repos" / "order"
    sha = _init_git_repo(repo_dir, {"file.txt": "base\n"})
    seen_dirs: dict[str, Path] = {}

    def record_p0(sandbox: Path, _spec: PolyglotTaskSpec) -> dict[str, int]:
        seen_dirs["P0"] = sandbox
        (sandbox / "marker_p0.txt").write_text("p0", encoding="utf-8")
        return {"tokens": 3}

    def record_p1(sandbox: Path, _spec: PolyglotTaskSpec) -> dict[str, int]:
        seen_dirs["P1"] = sandbox
        assert not (sandbox / "marker_p0.txt").exists()
        return {"tokens": 4}

    pass_cmd = (sys.executable, "-c", "import sys; sys.exit(0)")
    orders: set[tuple[str, ...]] = set()
    for seed in range(20):
        spec = PolyglotTaskSpec(
            task_id=f"order_{seed}",
            stack="python_uv",
            repo_url=str(repo_dir),
            commit_sha=sha,
            test_command=pass_cmd,
            p0_executor=record_p0 if seed == 0 else None,
            p1_executor=record_p1 if seed == 0 else None,
        )
        r = PolyglotGauntletRunner(
            sandbox_root=tmp_path / f"sb_{seed}",
            seed=seed,
            which_fn=lambda _bin: sys.executable,
        ).run_task(spec, task_index=seed)
        assert r.commit_sha == sha
        orders.add(tuple(r.trial_order))

    assert ("P0", "P1") in orders
    assert ("P1", "P0") in orders
    assert seen_dirs["P0"] != seen_dirs["P1"]


def test_oss_arena_integration_reexport(tmp_path: Path) -> None:
    assert "run_polyglot_gauntlet" in oss_arena.__all__
    assert "PolyglotGauntletRunner" in oss_arena.__all__
    assert "PolyglotTaskSpec" in oss_arena.__all__
    assert "POLYGLOT_STACKS" in oss_arena.__all__

    repo_dir = tmp_path / "repos" / "int"
    sha = _init_git_repo(repo_dir, {"main.py": "x = 1\n"})
    spec = oss_arena.PolyglotTaskSpec(
        task_id="int_1",
        stack="python_uv",
        repo_url=str(repo_dir),
        commit_sha=sha,
        test_command=(sys.executable, "-c", "import sys; sys.exit(0)"),
    )
    receipts = oss_arena.run_polyglot_gauntlet(
        [spec],
        sandbox_root=tmp_path / "int_sb",
        which_fn=lambda _bin: sys.executable,
    )
    assert len(receipts) == 1
    assert receipts[0].passed is True
    assert receipts[0].commit_sha == sha
