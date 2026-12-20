"""Unit and integration tests for scripts.behavioral_crosscheck (contracts C.2 & C.3)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.behavioral_crosscheck import (  # noqa: E402
    ProbeSpec,
    build_parser,
    main,
    run_crosscheck,
)

EXPECTED_TOP_KEYS = {
    "schema_version",
    "verdict",
    "revisions",
    "merge_order",
    "variant_trees",
    "ranking_source",
    "ranking_fallback_reason",
    "probes_coverage",
    "witnesses",
    "probes",
    "inconclusive_reason",
    "env_errors",
    "leaked_worktrees",
    "leaked_refs",
    "timestamp_utc",
}

VALID_VERDICTS = {
    "interaction_found",
    "no_interaction_in_probes",
    "inconclusive_merge_conflict",
    "inconclusive_env_error",
    "branch_already_broken",
}


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo_dir: Path, files: dict[str, str]) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.name", "Test Author")
    _git(repo_dir, "config", "user.email", "test@example.com")
    for rel_path, content in files.items():
        target = repo_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "base commit")
    return _git(repo_dir, "rev-parse", "HEAD")


def _commit_branch(repo_dir: Path, branch: str, base_ref: str, files: dict[str, str], msg: str) -> str:
    _git(repo_dir, "checkout", "-B", branch, base_ref)
    for rel_path, content in files.items():
        target = repo_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", msg)
    sha = _git(repo_dir, "rev-parse", "HEAD")
    _git(repo_dir, "checkout", "main")
    return sha


def _assert_common_schema(result: dict[str, Any]) -> None:
    assert set(result.keys()) == EXPECTED_TOP_KEYS
    assert result["schema_version"] == "1.0"
    assert result["verdict"] in VALID_VERDICTS
    assert set(result["revisions"].keys()) == {"base_sha", "a_sha", "b_sha"}
    assert set(result["variant_trees"].keys()) == {"base", "a", "b", "ab"}
    assert set(result["probes_coverage"].keys()) == {"total", "executed", "skipped"}
    assert result["ranking_source"] in {"fixture", "jev_live", "jev_file"}
    assert isinstance(result["witnesses"], list)
    assert isinstance(result["probes"], list)
    assert isinstance(result["env_errors"], list)
    assert isinstance(result["leaked_worktrees"], int)
    assert isinstance(result["leaked_refs"], int)
    assert isinstance(result["timestamp_utc"], str) and result["timestamp_utc"]


# ---------------------------------------------------------------------------
# 1. Zero (0) vs missing ID interaction-only witness AND valid zero-ID control
# ---------------------------------------------------------------------------


def test_zero_vs_missing_id_interaction_and_control(tmp_path: Path) -> None:
    repo = tmp_path / "repo_zero_id"
    wt_root = tmp_path / "wt_zero_id"
    base_sha = _init_repo(
        repo,
        {
            "producer.py": "def make_event(pos):\n    return {'id': pos + 1}\n",
            "watcher.py": "def has_id(event):\n    return 'id' in event and event['id'] is not None\n",
        },
    )
    a_sha = _commit_branch(
        repo,
        "branch-a",
        base_sha,
        {"producer.py": "def make_event(pos):\n    return {'id': pos}\n"},
        "producer starts IDs at 0",
    )
    b_sha = _commit_branch(
        repo,
        "branch-b",
        base_sha,
        {"watcher.py": "def has_id(event):\n    return bool(event.get('id'))\n"},
        "watcher checks truthiness",
    )
    _commit_branch(
        repo,
        "branch-b-control",
        base_sha,
        {"watcher.py": "def has_id(event):\n    return event.get('id') is not None\n"},
        "watcher checks is not None",
    )

    py = sys.executable
    probe_cmd = (
        f'"{py}" -c "import producer, watcher; '
        "ev = producer.make_event(0); "
        "assert watcher.has_id(ev), f'rejected valid event: {ev}'\""
    )
    probes = [ProbeSpec(probe_id="first_event", contract="id=0 must be accepted", cmd=probe_cmd)]

    result = run_crosscheck(
        base="main",
        branch_a="branch-a",
        branch_b="branch-b",
        probes=probes,
        repo_root=repo,
        worktree_root=wt_root,
    )
    _assert_common_schema(result)
    assert result["verdict"] == "interaction_found"
    assert len(result["witnesses"]) == 1
    witness = result["witnesses"][0]
    assert witness["probe_id"] == "first_event"
    assert witness["owning_revisions"] == [a_sha, b_sha]
    assert all(v is not None for v in result["variant_trees"].values())
    assert result["leaked_worktrees"] == 0
    assert result["leaked_refs"] == 0
    assert result["probes_coverage"] == {"total": 1, "executed": 1, "skipped": 0}

    # Control: B checks `event.get('id') is not None`
    control = run_crosscheck(
        base="main",
        branch_a="branch-a",
        branch_b="branch-b-control",
        probes=probes,
        repo_root=repo,
        worktree_root=wt_root,
    )
    _assert_common_schema(control)
    assert control["verdict"] == "no_interaction_in_probes"
    assert control["witnesses"] == []
    assert control["leaked_worktrees"] == 0
    assert control["leaked_refs"] == 0


# ---------------------------------------------------------------------------
# 2. Time units mismatch interaction
# ---------------------------------------------------------------------------


def test_time_units_mismatch_interaction(tmp_path: Path) -> None:
    repo = tmp_path / "repo_time_units"
    wt_root = tmp_path / "wt_time_units"
    base_sha = _init_repo(
        repo,
        {
            "emitter.py": "def timeout_value():\n    return 5000\n",
            "consumer.py": "def exceeds_sla(val):\n    return val > 10000\n",
        },
    )
    a_sha = _commit_branch(
        repo,
        "branch-a",
        base_sha,
        {"emitter.py": "def timeout_value():\n    return 5  # seconds\n"},
        "emit timeout in seconds",
    )
    b_sha = _commit_branch(
        repo,
        "branch-b",
        base_sha,
        {"consumer.py": "def exceeds_sla(val):\n    return val < 1000  # treats as ms\n"},
        "check timeout in milliseconds",
    )

    py = sys.executable
    probe_cmd = (
        f'"{py}" -c "import emitter, consumer; '
        "assert not consumer.exceeds_sla(emitter.timeout_value()), 'SLA unit mismatch'\""
    )
    result = run_crosscheck(
        base="main",
        branch_a="branch-a",
        branch_b="branch-b",
        probes=[ProbeSpec(probe_id="timeout_sla", contract="timeout respects SLA units", cmd=probe_cmd)],
        repo_root=repo,
        worktree_root=wt_root,
    )
    _assert_common_schema(result)
    assert result["verdict"] == "interaction_found"
    assert result["witnesses"][0]["owning_revisions"] == [a_sha, b_sha]


# ---------------------------------------------------------------------------
# 3. Schema default change interaction
# ---------------------------------------------------------------------------


def test_schema_default_change_interaction(tmp_path: Path) -> None:
    repo = tmp_path / "repo_schema_default"
    wt_root = tmp_path / "wt_schema_default"
    base_sha = _init_repo(
        repo,
        {
            "caller.py": "def build_payload():\n    return {'mode': 'strict'}\n",
            "schema.py": "def parse_mode(payload):\n    return payload.get('mode', 'strict')\n",
        },
    )
    a_sha = _commit_branch(
        repo,
        "branch-a",
        base_sha,
        {"caller.py": "def build_payload():\n    return {}\n"},
        "omit mode expecting strict default",
    )
    b_sha = _commit_branch(
        repo,
        "branch-b",
        base_sha,
        {"schema.py": "def parse_mode(payload):\n    return payload.get('mode', 'lenient')\n"},
        "change default mode to lenient",
    )

    py = sys.executable
    probe_cmd = (
        f'"{py}" -c "import caller, schema; '
        "assert schema.parse_mode(caller.build_payload()) == 'strict'\""
    )
    result = run_crosscheck(
        base="main",
        branch_a="branch-a",
        branch_b="branch-b",
        probes=[ProbeSpec(probe_id="default_mode", contract="omitted mode defaults to strict", cmd=probe_cmd)],
        repo_root=repo,
        worktree_root=wt_root,
    )
    _assert_common_schema(result)
    assert result["verdict"] == "interaction_found"
    assert result["witnesses"][0]["owning_revisions"] == [a_sha, b_sha]


# ---------------------------------------------------------------------------
# 4. Stale approval reuse interaction
# ---------------------------------------------------------------------------


def test_stale_approval_reuse_interaction(tmp_path: Path) -> None:
    repo = tmp_path / "repo_approval"
    wt_root = tmp_path / "wt_approval"
    base_sha = _init_repo(
        repo,
        {
            "approver.py": "def tokens_for_attempts():\n    return ['tok-1', 'tok-2']\n",
            "gate.py": "def validate(tokens):\n    return True\n",
        },
    )
    a_sha = _commit_branch(
        repo,
        "branch-a",
        base_sha,
        {"approver.py": "def tokens_for_attempts():\n    return ['tok-1', 'tok-1']\n"},
        "reuse approval token on second attempt",
    )
    b_sha = _commit_branch(
        repo,
        "branch-b",
        base_sha,
        {"gate.py": "def validate(tokens):\n    return len(set(tokens)) == len(tokens)\n"},
        "require single-use grant per attempt",
    )

    py = sys.executable
    probe_cmd = (
        f'"{py}" -c "import approver, gate; '
        "assert gate.validate(approver.tokens_for_attempts()), 'stale approval reused'\""
    )
    result = run_crosscheck(
        base="main",
        branch_a="branch-a",
        branch_b="branch-b",
        probes=[ProbeSpec(probe_id="stale_approval", contract="no stale approval reuse", cmd=probe_cmd)],
        repo_root=repo,
        worktree_root=wt_root,
    )
    _assert_common_schema(result)
    assert result["verdict"] == "interaction_found"
    assert result["witnesses"][0]["owning_revisions"] == [a_sha, b_sha]


# ---------------------------------------------------------------------------
# 5. Genuinely unrelated clean pair
# ---------------------------------------------------------------------------


def test_unrelated_clean_pair(tmp_path: Path) -> None:
    repo = tmp_path / "repo_clean"
    wt_root = tmp_path / "wt_clean"
    base_sha = _init_repo(
        repo,
        {
            "mod_a.py": "VALUE_A = 1\n",
            "mod_b.py": "VALUE_B = 1\n",
        },
    )
    _commit_branch(repo, "branch-a", base_sha, {"mod_a.py": "VALUE_A = 2\n"}, "update mod_a")
    _commit_branch(repo, "branch-b", base_sha, {"mod_b.py": "VALUE_B = 2\n"}, "update mod_b")

    py = sys.executable
    probe_cmd = f'"{py}" -c "import mod_a, mod_b; assert mod_a.VALUE_A > 0 and mod_b.VALUE_B > 0"'
    result = run_crosscheck(
        base="main",
        branch_a="branch-a",
        branch_b="branch-b",
        probes=[ProbeSpec(probe_id="positive_values", contract="values stay positive", cmd=probe_cmd)],
        repo_root=repo,
        worktree_root=wt_root,
    )
    _assert_common_schema(result)
    assert result["verdict"] == "no_interaction_in_probes"
    assert result["witnesses"] == []
    assert result["leaked_worktrees"] == 0
    assert result["leaked_refs"] == 0


# ---------------------------------------------------------------------------
# 6. Already-broken branch
# ---------------------------------------------------------------------------


def test_already_broken_branch(tmp_path: Path) -> None:
    repo = tmp_path / "repo_broken"
    wt_root = tmp_path / "wt_broken"
    base_sha = _init_repo(repo, {"svc.py": "def ok():\n    return True\n"})
    _commit_branch(repo, "branch-a", base_sha, {"svc.py": "def ok():\n    return False\n"}, "break svc")
    _commit_branch(repo, "branch-b", base_sha, {"other.py": "X = 1\n"}, "add other")

    py = sys.executable
    probe_cmd = f'"{py}" -c "import svc; assert svc.ok()"'
    result = run_crosscheck(
        base="main",
        branch_a="branch-a",
        branch_b="branch-b",
        probes=[ProbeSpec(probe_id="svc_ok", contract="svc.ok() returns True", cmd=probe_cmd)],
        repo_root=repo,
        worktree_root=wt_root,
    )
    _assert_common_schema(result)
    assert result["verdict"] == "branch_already_broken"
    assert result["leaked_worktrees"] == 0
    assert result["leaked_refs"] == 0


# ---------------------------------------------------------------------------
# 7. Merge conflict
# ---------------------------------------------------------------------------


def test_merge_conflict_is_inconclusive(tmp_path: Path) -> None:
    repo = tmp_path / "repo_conflict"
    wt_root = tmp_path / "wt_conflict"
    base_sha = _init_repo(repo, {"shared.py": "VALUE = 'base'\n"})
    _commit_branch(repo, "branch-a", base_sha, {"shared.py": "VALUE = 'a'\n"}, "set a")
    _commit_branch(repo, "branch-b", base_sha, {"shared.py": "VALUE = 'b'\n"}, "set b")

    py = sys.executable
    result = run_crosscheck(
        base="main",
        branch_a="branch-a",
        branch_b="branch-b",
        probes=[ProbeSpec(probe_id="noop", contract="noop", cmd=f'"{py}" -c "pass"')],
        repo_root=repo,
        worktree_root=wt_root,
    )
    _assert_common_schema(result)
    assert result["verdict"] == "inconclusive_merge_conflict"
    assert isinstance(result["inconclusive_reason"], str) and result["inconclusive_reason"]
    assert result["leaked_worktrees"] == 0
    assert result["leaked_refs"] == 0


# ---------------------------------------------------------------------------
# 8. Env error / missing dependency / timeout
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("exit_code", [127, 2])
def test_env_error_exit_codes(tmp_path: Path, exit_code: int) -> None:
    repo = tmp_path / f"repo_env_{exit_code}"
    wt_root = tmp_path / f"wt_env_{exit_code}"
    base_sha = _init_repo(repo, {"a.py": "A = 1\n", "b.py": "B = 1\n"})
    _commit_branch(repo, "branch-a", base_sha, {"a.py": "A = 2\n"}, "a")
    _commit_branch(repo, "branch-b", base_sha, {"b.py": "B = 2\n"}, "b")

    py = sys.executable
    cmd = f'"{py}" -c "import sys; sys.exit({exit_code})"'
    result = run_crosscheck(
        base="main",
        branch_a="branch-a",
        branch_b="branch-b",
        probes=[ProbeSpec(probe_id="env_fail", contract="env check", cmd=cmd)],
        repo_root=repo,
        worktree_root=wt_root,
    )
    _assert_common_schema(result)
    assert result["verdict"] == "inconclusive_env_error"
    assert len(result["env_errors"]) > 0
    assert result["leaked_worktrees"] == 0
    assert result["leaked_refs"] == 0


def test_probe_timeout_is_env_error(tmp_path: Path) -> None:
    repo = tmp_path / "repo_timeout"
    wt_root = tmp_path / "wt_timeout"
    base_sha = _init_repo(repo, {"a.py": "A = 1\n", "b.py": "B = 1\n"})
    _commit_branch(repo, "branch-a", base_sha, {"a.py": "A = 2\n"}, "a")
    _commit_branch(repo, "branch-b", base_sha, {"b.py": "B = 2\n"}, "b")

    py = sys.executable
    cmd = f'"{py}" -c "import threading; threading.Event().wait(30)"'
    result = run_crosscheck(
        base="main",
        branch_a="branch-a",
        branch_b="branch-b",
        probes=[ProbeSpec(probe_id="slow_probe", contract="must finish quickly", cmd=cmd, timeout_s=1)],
        repo_root=repo,
        worktree_root=wt_root,
        timeout_s=1,
    )
    _assert_common_schema(result)
    assert result["verdict"] == "inconclusive_env_error"
    assert len(result["env_errors"]) > 0
    assert result["leaked_worktrees"] == 0
    assert result["leaked_refs"] == 0


# ---------------------------------------------------------------------------
# 9. Credential scrubbing & protected checkout isolation
# ---------------------------------------------------------------------------


def test_credential_scrubbing_and_checkout_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_keys = ["JEV_API_KEY", "GITHUB_TOKEN", "GH_TOKEN", "OPENAI_API_KEY"]
    for key in secret_keys:
        monkeypatch.setenv(key, f"dummy-{key}")

    repo = tmp_path / "repo_scrub"
    wt_root = tmp_path / "wt_scrub"
    base_sha = _init_repo(repo, {"a.py": "A = 1\n", "b.py": "B = 1\n"})
    _commit_branch(repo, "branch-a", base_sha, {"a.py": "A = 2\n"}, "a")
    _commit_branch(repo, "branch-b", base_sha, {"b.py": "B = 2\n"}, "b")

    head_before = _git(repo, "rev-parse", "HEAD")
    branch_before = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    status_before = _git(repo, "status", "--porcelain")

    py = sys.executable
    probe_cmd = (
        f'"{py}" -c "import os; '
        f"leaked = [k for k in {secret_keys!r} if k in os.environ]; "
        "assert not leaked, f'leaked env vars: {leaked}'\""
    )
    result = run_crosscheck(
        base="main",
        branch_a="branch-a",
        branch_b="branch-b",
        probes=[ProbeSpec(probe_id="scrub_check", contract="no secrets in probe env", cmd=probe_cmd)],
        repo_root=repo,
        worktree_root=wt_root,
    )
    _assert_common_schema(result)
    assert result["verdict"] == "no_interaction_in_probes"
    assert _git(repo, "rev-parse", "HEAD") == head_before
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == branch_before
    assert _git(repo, "status", "--porcelain") == status_before
    assert result["leaked_worktrees"] == 0
    assert result["leaked_refs"] == 0


# ---------------------------------------------------------------------------
# 10. Jev ranking reorders probes without dropping any required probe
# ---------------------------------------------------------------------------


def test_jev_ranking_reorders_without_dropping_probes(tmp_path: Path) -> None:
    repo = tmp_path / "repo_jev"
    wt_root = tmp_path / "wt_jev"
    base_sha = _init_repo(
        repo,
        {
            "producer.py": "def make_event(pos):\n    return {'id': pos + 1}\n",
            "watcher.py": "def has_id(event):\n    return 'id' in event and event['id'] is not None\n",
        },
    )
    _commit_branch(
        repo,
        "branch-a",
        base_sha,
        {"producer.py": "def make_event(pos):\n    return {'id': pos}\n"},
        "producer starts at 0",
    )
    _commit_branch(
        repo,
        "branch-b",
        base_sha,
        {"watcher.py": "def has_id(event):\n    return bool(event.get('id'))\n"},
        "watcher checks truthiness",
    )

    py = sys.executable
    probes = [
        ProbeSpec(
            probe_id="witness_probe",
            contract="id=0 accepted",
            cmd=f'"{py}" -c "import producer, watcher; assert watcher.has_id(producer.make_event(0))"',
        ),
        ProbeSpec(
            probe_id="benign_probe",
            contract="id=1 accepted",
            cmd=f'"{py}" -c "import producer, watcher; assert watcher.has_id(producer.make_event(1))"',
        ),
    ]

    jev_file = tmp_path / "jev_answers.json"
    jev_file.write_text(
        json.dumps({"scores": {"benign_probe": 1.0, "witness_probe": 0.0}}),
        encoding="utf-8",
    )

    result = run_crosscheck(
        base="main",
        branch_a="branch-a",
        branch_b="branch-b",
        probes=probes,
        repo_root=repo,
        worktree_root=wt_root,
        jev_answers_path=jev_file,
    )
    _assert_common_schema(result)
    assert result["ranking_source"] == "jev_file"
    assert result["probes"][0]["probe_id"] == "benign_probe"
    assert result["probes_coverage"] == {"total": 2, "executed": 2, "skipped": 0}
    assert result["verdict"] == "interaction_found"
    assert any(w["probe_id"] == "witness_probe" for w in result["witnesses"])


@pytest.mark.parametrize(
    "bad_payload",
    [
        '{"scores": {"a": 0.5, "a": 0.9}}',
        '{"scores": {"a": 1.5}}',
        '{"scores": {"a": true}}',
    ],
)
def test_jev_invalid_json_raises_value_error(tmp_path: Path, bad_payload: str) -> None:
    repo = tmp_path / "repo_jev_bad"
    wt_root = tmp_path / "wt_jev_bad"
    base_sha = _init_repo(repo, {"a.py": "A = 1\n", "b.py": "B = 1\n"})
    _commit_branch(repo, "branch-a", base_sha, {"a.py": "A = 2\n"}, "a")
    _commit_branch(repo, "branch-b", base_sha, {"b.py": "B = 2\n"}, "b")

    jev_file = tmp_path / "jev_bad.json"
    jev_file.write_text(bad_payload, encoding="utf-8")

    py = sys.executable
    with pytest.raises(ValueError):
        run_crosscheck(
            base="main",
            branch_a="branch-a",
            branch_b="branch-b",
            probes=[ProbeSpec(probe_id="a", contract="c", cmd=f'"{py}" -c "pass"')],
            repo_root=repo,
            worktree_root=wt_root,
            jev_answers_path=jev_file,
        )


# ---------------------------------------------------------------------------
# 11. CLI exit codes & JSON schema contract
# ---------------------------------------------------------------------------


def test_cli_exit_codes_and_json_schema(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    parser = build_parser()
    assert parser is not None

    # Invalid CLI args -> exit 2
    assert main(["--definitely-not-a-valid-flag"]) == 2

    repo = tmp_path / "repo_cli"
    wt_root = tmp_path / "wt_cli"
    base_sha = _init_repo(
        repo,
        {
            "producer.py": "def make_event(pos):\n    return {'id': pos + 1}\n",
            "watcher.py": "def has_id(event):\n    return 'id' in event and event['id'] is not None\n",
            "shared.py": "VALUE = 'base'\n",
        },
    )
    _commit_branch(
        repo,
        "clean-a",
        base_sha,
        {"producer.py": "def make_event(pos):\n    return {'id': pos + 2}\n"},
        "clean a",
    )
    _commit_branch(
        repo,
        "clean-b",
        base_sha,
        {"watcher.py": "def has_id(event):\n    return event.get('id') is not None\n"},
        "clean b",
    )
    _commit_branch(
        repo,
        "int-a",
        base_sha,
        {"producer.py": "def make_event(pos):\n    return {'id': pos}\n"},
        "int a",
    )
    _commit_branch(
        repo,
        "int-b",
        base_sha,
        {"watcher.py": "def has_id(event):\n    return bool(event.get('id'))\n"},
        "int b",
    )
    _commit_branch(
        repo,
        "broken-a",
        base_sha,
        {"producer.py": "def make_event(pos):\n    return {}\n"},
        "broken a",
    )
    _commit_branch(
        repo,
        "conf-a",
        base_sha,
        {"shared.py": "VALUE = 'a'\n"},
        "conf a",
    )
    _commit_branch(
        repo,
        "conf-b",
        base_sha,
        {"shared.py": "VALUE = 'b'\n"},
        "conf b",
    )

    py = sys.executable
    probes_file = tmp_path / "probes.json"
    probes_file.write_text(
        json.dumps(
            [
                {
                    "probe_id": "first_event",
                    "contract": "id=0 accepted",
                    "cmd": f'"{py}" -c "import producer, watcher; assert watcher.has_id(producer.make_event(0))"',
                }
            ]
        ),
        encoding="utf-8",
    )

    def _run_cli(branch_a: str, branch_b: str, extra: list[str] | None = None) -> tuple[int, dict[str, Any]]:
        args = [
            "--base",
            "main",
            "--a",
            branch_a,
            "--b",
            branch_b,
            "--probes",
            str(probes_file),
            "--repo-root",
            str(repo),
            "--worktree-root",
            str(wt_root),
            "--json",
        ]
        if extra:
            args.extend(extra)
        code = main(args)
        out = capsys.readouterr().out
        payload = json.loads(out)
        _assert_common_schema(payload)
        return code, payload

    # no_interaction_in_probes -> exit 0
    code, payload = _run_cli("clean-a", "clean-b")
    assert code == 0
    assert payload["verdict"] == "no_interaction_in_probes"

    # interaction_found -> exit 1
    code, payload = _run_cli("int-a", "int-b")
    assert code == 1
    assert payload["verdict"] == "interaction_found"

    # interaction_found with --advisory -> exit 0
    code, payload = _run_cli("int-a", "int-b", extra=["--advisory"])
    assert code == 0
    assert payload["verdict"] == "interaction_found"

    # branch_already_broken -> exit 1
    code, payload = _run_cli("broken-a", "clean-b")
    assert code == 1
    assert payload["verdict"] == "branch_already_broken"

    # inconclusive_merge_conflict -> exit 3
    code, payload = _run_cli("conf-a", "conf-b")
    assert code == 3
    assert payload["verdict"] == "inconclusive_merge_conflict"


# ---------------------------------------------------------------------------
# 12. Seam 3: Live Jev auto-wiring, fallback reasons, --require-live-ranking, ledger
# ---------------------------------------------------------------------------


def _setup_two_probe_repo(tmp_path: Path, name: str) -> tuple[Path, Path, Path]:
    repo = tmp_path / f"repo_{name}"
    wt_root = tmp_path / f"wt_{name}"
    base_sha = _init_repo(
        repo,
        {
            "producer.py": "def make_event(pos):\n    return {'id': pos + 1}\n",
            "watcher.py": "def has_id(event):\n    return 'id' in event and event['id'] is not None\n",
        },
    )
    _commit_branch(
        repo,
        "branch-a",
        base_sha,
        {"producer.py": "def make_event(pos):\n    return {'id': pos + 2}\n"},
        "clean a",
    )
    _commit_branch(
        repo,
        "branch-b",
        base_sha,
        {"watcher.py": "def has_id(event):\n    return event.get('id') is not None\n"},
        "clean b",
    )
    py = sys.executable
    probes_file = tmp_path / f"probes_{name}.json"
    probes_file.write_text(
        json.dumps(
            [
                {
                    "probe_id": "p_low",
                    "contract": "id=0 accepted",
                    "cmd": f'"{py}" -c "import producer, watcher; assert watcher.has_id(producer.make_event(0))"',
                },
                {
                    "probe_id": "p_high",
                    "contract": "id=1 accepted",
                    "cmd": f'"{py}" -c "import producer, watcher; assert watcher.has_id(producer.make_event(1))"',
                },
            ]
        ),
        encoding="utf-8",
    )
    return repo, wt_root, probes_file


def test_cli_auto_wires_live_jev_transport_and_writes_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from scripts import jev_adapter

    repo, wt_root, probes_file = _setup_two_probe_repo(tmp_path, "live_wire")
    ledger_path = tmp_path / "ops" / "routing_ledger.jsonl"
    monkeypatch.setenv("JEV_API_KEY", "test-dummy-key")
    monkeypatch.setattr(jev_adapter, "is_configured", lambda: True)

    calls: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []

    def _fake_ask_pack(state: dict[str, Any], questions: list[dict[str, Any]], **kwargs: Any) -> jev_adapter.JevDecision:
        calls.append((state, questions))
        return jev_adapter.JevDecision(
            status="ok",
            answer={
                "model": "jev-1.16.0",
                "answers": {
                    "p_low": {"type": "noul", "noul": 0.1},
                    "p_high": {"type": "noul", "noul": 0.9},
                },
                "usage": {"input_tokens": 123, "estimated_usd_cost": 0.000123},
            },
            requested_model="jev-1.16.0",
            answered_model="jev-1.16.0",
            state_digest="abc123",
            latency_ms=42,
            attempts=1,
            input_tokens=123,
            fallback_reason=None,
        )

    monkeypatch.setattr(jev_adapter, "ask_pack", _fake_ask_pack)

    code = main(
        [
            "--base",
            "main",
            "--a",
            "branch-a",
            "--b",
            "branch-b",
            "--probes-file",
            str(probes_file),
            "--repo-root",
            str(repo),
            "--worktree-root",
            str(wt_root),
            "--jev-rank",
            "--ledger-path",
            str(ledger_path),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    _assert_common_schema(payload)
    assert code == 0
    assert len(calls) == 1
    _state, sent_questions = calls[0]
    assert sent_questions
    for q in sent_questions:
        assert "instructions" in q and q["instructions"]
        assert "question" not in q
    assert payload["ranking_source"] == "jev_live"
    assert payload["ranking_fallback_reason"] is None
    assert payload["probes"][0]["probe_id"] == "p_high"

    assert ledger_path.is_file()
    rows = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1
    receipt = rows[0]
    assert receipt["event"] == "jev_crosscheck_rank"
    assert receipt["ranking_source"] == "jev_live"
    assert receipt["ranking_fallback_reason"] is None
    assert receipt["latency_ms"] == 42
    assert receipt["input_tokens"] == 123
    assert receipt["estimated_usd_cost"] == pytest.approx(0.000123)
    assert receipt["model"] == "jev-1.16.0"
    assert receipt["timestamp_utc"]


def test_cli_explicit_jev_answers_is_jev_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, wt_root, probes_file = _setup_two_probe_repo(tmp_path, "jev_file_mode")
    ledger_path = tmp_path / "ops" / "routing_ledger.jsonl"
    answers_file = tmp_path / "answers.json"
    answers_file.write_text(json.dumps({"scores": {"p_high": 0.95, "p_low": 0.05}}), encoding="utf-8")

    code = main(
        [
            "--base",
            "main",
            "--a",
            "branch-a",
            "--b",
            "branch-b",
            "--probes-file",
            str(probes_file),
            "--repo-root",
            str(repo),
            "--worktree-root",
            str(wt_root),
            "--jev-rank",
            "--jev-answers",
            str(answers_file),
            "--ledger-path",
            str(ledger_path),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    _assert_common_schema(payload)
    assert code == 0
    assert payload["ranking_source"] == "jev_file"
    assert payload["ranking_fallback_reason"] is None
    assert payload["probes"][0]["probe_id"] == "p_high"


def test_cli_jev_rank_missing_api_key_falls_back_with_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from scripts import jev_adapter

    repo, wt_root, probes_file = _setup_two_probe_repo(tmp_path, "missing_key")
    ledger_path = tmp_path / "ops" / "routing_ledger.jsonl"
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.setattr(jev_adapter, "is_configured", lambda: False)

    code = main(
        [
            "--base",
            "main",
            "--a",
            "branch-a",
            "--b",
            "branch-b",
            "--probes-file",
            str(probes_file),
            "--repo-root",
            str(repo),
            "--worktree-root",
            str(wt_root),
            "--jev-rank",
            "--ledger-path",
            str(ledger_path),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    _assert_common_schema(payload)
    assert code == 0
    assert payload["ranking_source"] == "fixture"
    assert payload["ranking_fallback_reason"] == "jev_api_key_missing"


def test_cli_require_live_ranking_fails_closed_exit_3(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from scripts import jev_adapter

    repo, wt_root, probes_file = _setup_two_probe_repo(tmp_path, "fail_closed")
    ledger_path = tmp_path / "ops" / "routing_ledger.jsonl"
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.setattr(jev_adapter, "is_configured", lambda: False)

    code = main(
        [
            "--base",
            "main",
            "--a",
            "branch-a",
            "--b",
            "branch-b",
            "--probes-file",
            str(probes_file),
            "--repo-root",
            str(repo),
            "--worktree-root",
            str(wt_root),
            "--jev-rank",
            "--require-live-ranking",
            "--advisory",
            "--ledger-path",
            str(ledger_path),
            "--json",
        ]
    )
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    _assert_common_schema(payload)
    assert code == 3
    assert payload["verdict"] == "inconclusive_env_error"
    assert payload["inconclusive_reason"] == "live_ranking_required"
    assert payload["ranking_source"] == "fixture"
    assert payload["ranking_fallback_reason"] == "jev_api_key_missing"
    assert "live Jev ranking required" in captured.err

    # Also verify empty live score set fails closed with exit 3
    monkeypatch.setattr(jev_adapter, "is_configured", lambda: True)
    monkeypatch.setattr(
        jev_adapter,
        "ask_pack",
        lambda state, questions, **kwargs: jev_adapter.JevDecision(
            status="ok",
            answer={"model": "jev-1.16.0", "answers": {}},
            requested_model="jev-1.16.0",
            answered_model="jev-1.16.0",
            state_digest="empty123",
            latency_ms=12,
            attempts=1,
            input_tokens=50,
            fallback_reason=None,
        ),
    )
    code_empty = main(
        [
            "--base",
            "main",
            "--a",
            "branch-a",
            "--b",
            "branch-b",
            "--probes-file",
            str(probes_file),
            "--repo-root",
            str(repo),
            "--worktree-root",
            str(wt_root),
            "--jev-rank",
            "--require-live-ranking",
            "--advisory",
            "--ledger-path",
            str(ledger_path),
            "--json",
        ]
    )
    empty_payload = json.loads(capsys.readouterr().out)
    assert code_empty == 3
    assert empty_payload["verdict"] == "inconclusive_env_error"
    assert empty_payload["inconclusive_reason"] == "live_ranking_required"
    assert empty_payload["ranking_source"] == "fixture"
    assert empty_payload["ranking_fallback_reason"] == "empty_live_scores"

    # Also verify --require-live-ranking with --jev-answers fails closed with exit 3
    answers_file = tmp_path / "saved_answers.json"
    answers_file.write_text(
        json.dumps({"answers": {"p_low": {"type": "noul", "noul": 0.1}, "p_high": {"type": "noul", "noul": 0.9}}}),
        encoding="utf-8",
    )
    code_file = main(
        [
            "--base",
            "main",
            "--a",
            "branch-a",
            "--b",
            "branch-b",
            "--probes-file",
            str(probes_file),
            "--repo-root",
            str(repo),
            "--worktree-root",
            str(wt_root),
            "--jev-answers",
            str(answers_file),
            "--require-live-ranking",
            "--ledger-path",
            str(ledger_path),
            "--json",
        ]
    )
    file_payload = json.loads(capsys.readouterr().out)
    assert code_file == 3
    assert file_payload["verdict"] == "inconclusive_env_error"
    assert file_payload["inconclusive_reason"] == "live_ranking_required"
    assert file_payload["ranking_source"] == "jev_file"

    # Also verify transport error fails closed with exit 3
    monkeypatch.setattr(jev_adapter, "is_configured", lambda: True)

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("network down")

    monkeypatch.setattr(jev_adapter, "ask_pack", _boom)

    code2 = main(
        [
            "--base",
            "main",
            "--a",
            "branch-a",
            "--b",
            "branch-b",
            "--probes-file",
            str(probes_file),
            "--repo-root",
            str(repo),
            "--worktree-root",
            str(wt_root),
            "--jev-rank",
            "--require-live-ranking",
            "--ledger-path",
            str(ledger_path),
            "--json",
        ]
    )
    captured2 = capsys.readouterr()
    payload2 = json.loads(captured2.out)
    _assert_common_schema(payload2)
    assert code2 == 3
    assert payload2["verdict"] == "inconclusive_env_error"
    assert payload2["inconclusive_reason"] == "live_ranking_required"
    assert payload2["ranking_source"] == "fixture"
    assert payload2["ranking_fallback_reason"].startswith("transport_error: RuntimeError:")
