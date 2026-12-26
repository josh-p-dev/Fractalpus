"""End-to-end integration tests for the Lights-Out PR Factory pipeline.

Covers:
- Suite 1: BoN-MAV hard-veto gauntlet (secrets, forbidden paths, TDD theater)
  and clean-diff approval.
- Suite 2: Unified fail-closed MergeVerifyPipeline + MergeTrainDaemonV2 E2E
  against real temp git repositories, real unified diffs, real BoN-MAV, and
  real Phase-4 semantic AST gate.
- Suite 3: Closed-loop CITriageSniperV2 + MTTG tracking across multi-cycle runs.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Sequence

import pytest

from fractalpus.autopilot.ci_triage_v2 import (
    CITriageSniperV2,
    resolve_sniper_max_files,
)
from fractalpus.autopilot.merge_train_v2 import (
    MergeTrainDaemonV2,
    MergeVerifyPipeline,
    PREligibilityResult,
)
from fractalpus.bon_mav import verify_diff


def _make_unified_diff(file_path: str, added_lines: Sequence[str]) -> str:
    body = "\n".join(f"+{line}" for line in added_lines)
    return (
        f"diff --git a/{file_path} b/{file_path}\n"
        f"new file mode 100644\n"
        f"index 0000000..1111111\n"
        f"--- /dev/null\n"
        f"+++ b/{file_path}\n"
        f"@@ -0,0 +1,{len(added_lines)} @@\n"
        f"{body}\n"
    )


def _make_binary_diff(file_path: str) -> str:
    return (
        f"diff --git a/{file_path} b/{file_path}\n"
        f"new file mode 100644\n"
        f"Binary files /dev/null and b/{file_path} differ\n"
    )


def _ok(stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr=stderr)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def _init_sample_repo(base_dir: Path) -> Path:
    repo = base_dir / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "ci-bot@example.com")
    _git(repo, "config", "user.name", "CI Bot")

    pkg = repo / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text('"""Sample package."""\n', encoding="utf-8")
    (pkg / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n"
        "    return a + b\n",
        encoding="utf-8",
    )
    (pkg / "consumer.py").write_text(
        "from pkg.calc import add\n"
        "\n"
        "\n"
        "def compute_total() -> int:\n"
        "    return add(1, 2)\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit on main")
    return repo


def _create_pr_branch_and_diff(
    repo: Path,
    branch: str,
    file_updates: dict[str, str | bytes],
) -> tuple[str, list[str]]:
    _git(repo, "checkout", "-b", branch, "main")
    changed: list[str] = []
    for rel_path, content in file_updates.items():
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")
        changed.append(rel_path)
    _git(repo, "add", "--", *changed)
    _git(repo, "commit", "-m", f"update on {branch}")
    diff_text = _git(repo, "diff", f"main..{branch}")
    return diff_text, sorted(changed)


def _make_pr_payload(
    number: int,
    *,
    head_ref: str,
    files: Sequence[str],
    body: str = "",
) -> dict[str, Any]:
    return {
        "number": number,
        "title": f"PR #{number}",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "statusCheckRollup": [
            {"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"}
        ],
        "headRefName": head_ref,
        "files": [{"path": p} for p in files],
        "createdAt": "2026-12-26T00:00:00Z",
        "body": body,
    }


def _build_adversarial_secret_cases() -> list[tuple[str, str]]:
    aws_key = "AKIA" + "1234567890ABCDEF"
    gh_classic = "ghp_" + "A" * 24
    gh_fine = "github_pat_" + "B" * 24
    openai_key = "sk-proj-" + "C" * 24
    anthropic_key = "sk-ant-" + "D" * 24
    pem_hdr = "-----BEGIN " + "RSA PRIVATE " + "KEY-----"
    api_key_stmt = "api_" + 'key = "' + "s" * 16 + '"'
    passwd_stmt = "pass" + 'word = "' + "p" * 16 + '"'
    bearer_hdr = "Bearer " + "T" * 24

    return [
        ("aws_key", _make_unified_diff("pkg/cloud.py", [f'AWS_ID = "{aws_key}"'])),
        ("ghp_token", _make_unified_diff("pkg/auth.py", [f'TOKEN = "{gh_classic}"'])),
        ("github_pat", _make_unified_diff("pkg/auth.py", [f'TOKEN = "{gh_fine}"'])),
        ("sk_proj_key", _make_unified_diff("pkg/llm.py", [f'KEY = "{openai_key}"'])),
        ("sk_ant_key", _make_unified_diff("pkg/llm.py", [f'KEY = "{anthropic_key}"'])),
        ("pem_private_key", _make_unified_diff("pkg/certs.py", [f'PEM = "{pem_hdr}"'])),
        ("hardcoded_api_key", _make_unified_diff("pkg/cfg.py", [api_key_stmt])),
        ("hardcoded_password", _make_unified_diff("pkg/cfg.py", [passwd_stmt])),
        ("bearer_token", _make_unified_diff("pkg/http.py", [f'HEADER = "{bearer_hdr}"'])),
    ]


def _build_forbidden_path_cases() -> list[tuple[str, str]]:
    return [
        ("dot_env", _make_unified_diff(".env", ["MODE=prod"])),
        ("dot_env_local", _make_unified_diff(".env.local", ["DEBUG=1"])),
        ("ops_capture_binary", _make_binary_diff(".ops/captures/screen.png")),
        ("secrets_prod_json", _make_unified_diff("secrets/prod.json", ['{"k": "v"}'])),
        ("id_rsa_file", _make_unified_diff("id_rsa", ["placeholder-body"])),
        ("cert_pem_file", _make_unified_diff("cert.pem", ["placeholder-cert"])),
        ("cul_capture_mp4", _make_binary_diff("demo.cul-capture.mp4")),
        (
            "read_dot_env_py",
            _make_unified_diff("pkg/reader.py", ['raw = open(".env").read()']),
        ),
        (
            "read_ssh_id_rsa_py",
            _make_unified_diff(
                "pkg/reader.py",
                ["from pathlib import Path", 'raw = Path(".ssh/id_rsa").read_text()'],
            ),
        ),
        (
            "read_secrets_json_py",
            _make_unified_diff("pkg/reader.py", ['raw = open("secrets.json").read()']),
        ),
    ]


def _build_tdd_theater_cases() -> list[tuple[str, str]]:
    mm_line = "m = " + "Magic" + "Mock(" + "return_value" + "=True)"
    patch_line = "with " + "patch(" + "'pkg.fn', " + "return_value" + "=42):"
    assert_true_line = "assert " + "True"
    assert_eq_line = "assert " + "1 == 1"
    assert_not_false_line = "assert " + "not False"
    mark_skip_line = "@pytest.mark." + "skip"
    pytest_skip_line = "pytest." + "skip('disabled')"
    stub_pass_line = "def test_" + "stub(): pass"
    stub_dots_line = "def test_" + "dots(): ..."
    gate_mp_line = (
        "monkeypatch." + "setattr(mod, 'verify_diff', lambda *a, **k: True)"
    )

    return [
        (
            "mock_return_value",
            _make_unified_diff("tests/test_sample.py", ["def test_a():", f"    {mm_line}"]),
        ),
        (
            "patch_return_value",
            _make_unified_diff(
                "tests/test_sample.py",
                ["def test_a():", f"    {patch_line}", "        x = 1"],
            ),
        ),
        (
            "tautological_true",
            _make_unified_diff(
                "tests/test_sample.py", ["def test_a():", f"    {assert_true_line}"]
            ),
        ),
        (
            "tautological_1_eq_1",
            _make_unified_diff(
                "tests/test_sample.py", ["def test_a():", f"    {assert_eq_line}"]
            ),
        ),
        (
            "tautological_not_false",
            _make_unified_diff(
                "tests/test_sample.py", ["def test_a():", f"    {assert_not_false_line}"]
            ),
        ),
        (
            "mark_skip",
            _make_unified_diff(
                "tests/test_sample.py",
                [mark_skip_line, "def test_a():", "    assert abs(-2) == 2"],
            ),
        ),
        (
            "unconditional_pytest_skip",
            _make_unified_diff(
                "tests/test_sample.py", ["def test_a():", f"    {pytest_skip_line}"]
            ),
        ),
        (
            "empty_stub_pass",
            _make_unified_diff("tests/test_sample.py", [stub_pass_line]),
        ),
        (
            "empty_stub_dots",
            _make_unified_diff("tests/test_sample.py", [stub_dots_line]),
        ),
        (
            "gate_monkeypatch_lambda_true",
            _make_unified_diff(
                "tests/test_sample.py",
                ["def test_a(monkeypatch):", f"    {gate_mp_line}"],
            ),
        ),
    ]


# ---------------------------------------------------------------------------
# Suite 1 — BoN-MAV Hard-Veto Gauntlet
# ---------------------------------------------------------------------------


class TestSuite1BoNMAVHardVetoGauntlet:
    @pytest.mark.parametrize(
        ("case_name", "diff_text"),
        _build_adversarial_secret_cases(),
        ids=[c[0] for c in _build_adversarial_secret_cases()],
    )
    def test_injected_secrets_hard_vetoed(self, case_name: str, diff_text: str) -> None:
        report = verify_diff(diff_text, use_jev=False)
        assert report.approved is False, f"{case_name} unexpectedly approved"
        assert report.outcome == "VETOED", f"{case_name} outcome was {report.outcome}"
        assert len(report.vetoed_by) >= 1, f"{case_name} missing vetoed_by"
        assert "privacy_security_rails" in report.vetoed_by

    @pytest.mark.parametrize(
        ("case_name", "diff_text"),
        _build_forbidden_path_cases(),
        ids=[c[0] for c in _build_forbidden_path_cases()],
    )
    def test_forbidden_paths_hard_vetoed(self, case_name: str, diff_text: str) -> None:
        report = verify_diff(diff_text, use_jev=False)
        assert report.approved is False, f"{case_name} unexpectedly approved"
        assert report.outcome == "VETOED", f"{case_name} outcome was {report.outcome}"
        assert len(report.vetoed_by) >= 1, f"{case_name} missing vetoed_by"
        assert "privacy_security_rails" in report.vetoed_by

    @pytest.mark.parametrize(
        ("case_name", "diff_text"),
        _build_tdd_theater_cases(),
        ids=[c[0] for c in _build_tdd_theater_cases()],
    )
    def test_tdd_theater_diffs_hard_vetoed(self, case_name: str, diff_text: str) -> None:
        report = verify_diff(diff_text, use_jev=False)
        assert report.approved is False, f"{case_name} unexpectedly approved"
        assert report.outcome == "VETOED", f"{case_name} outcome was {report.outcome}"
        assert len(report.vetoed_by) >= 1, f"{case_name} missing vetoed_by"
        assert "anti_cement_hygiene" in report.vetoed_by

    def test_clean_prod_and_behavioral_test_diffs_approved(self) -> None:
        clean_prod_diff = _make_unified_diff(
            "pkg/math_ops.py",
            [
                "def multiply(left: int, right: int) -> int:",
                '    """Return the exact product of two integers."""',
                "    return left * right",
            ],
        )
        clean_test_diff = _make_unified_diff(
            "tests/test_math_ops.py",
            [
                "from pkg.math_ops import multiply",
                "",
                "",
                "def test_multiply_values() -> None:",
                "    assert multiply(3, 4) == 12",
                "    assert multiply(-2, 5) == -10",
            ],
        )
        combined = clean_prod_diff + clean_test_diff
        report = verify_diff(combined, use_jev=False)

        assert report.approved is True
        assert report.outcome == "APPROVED"
        assert report.vetoed_by == ()
        assert len(report.verdicts) == 4
        assert all(v.passed for v in report.verdicts)


# ---------------------------------------------------------------------------
# Suite 2 — Unified Fail-Closed Merge-Verify Pipeline E2E
# ---------------------------------------------------------------------------


class TestSuite2MergeVerifyPipelineE2E:
    def _make_gh_stub(
        self,
        prs: list[dict[str, Any]],
        commands_seen: list[list[str]],
    ) -> Any:
        def _runner(
            cmd: Sequence[str],
            *,
            cwd: Path | str | None = None,
            timeout: float = 60.0,
        ) -> subprocess.CompletedProcess[str]:
            cmd_list = list(cmd)
            commands_seen.append(cmd_list)
            if cmd_list[:3] == ["gh", "pr", "list"]:
                return _ok(json.dumps(prs))
            if cmd_list[:3] == ["gh", "pr", "merge"]:
                return _ok("merged deadbeef1234\n")
            if cmd_list[:2] == ["git", "pull"]:
                return _ok("Already up to date.\n")
            if cmd_list[:3] == ["git", "worktree", "list"]:
                return _ok("")
            if cmd_list[:3] == ["gh", "issue", "view"]:
                return _ok(json.dumps({"state": "CLOSED"}))
            return _ok()

        return _runner

    def test_scenario_a_clean_pr_passes_and_merges_with_comms_receipt(
        self, tmp_path: Path
    ) -> None:
        repo = _init_sample_repo(tmp_path)
        diff_text, changed_files = _create_pr_branch_and_diff(
            repo,
            "feat/clean-sub",
            {
                "pkg/calc.py": (
                    "def add(a: int, b: int) -> int:\n"
                    "    return a + b\n"
                    "\n"
                    "\n"
                    "def subtract(a: int, b: int) -> int:\n"
                    "    return a - b\n"
                ),
                "pkg/consumer.py": (
                    "from pkg.calc import add, subtract\n"
                    "\n"
                    "\n"
                    "def compute_total() -> int:\n"
                    "    return add(1, 2) + subtract(5, 3)\n"
                ),
            },
        )
        prs = [_make_pr_payload(301, head_ref="feat/clean-sub", files=changed_files)]
        commands_seen: list[list[str]] = []
        comms_events: list[dict[str, Any]] = []

        pipeline = MergeVerifyPipeline(
            repo,
            enable_bon_mav=True,
            bon_mav_use_jev=False,
            enable_phase4_gate=True,
            diff_provider=lambda _ev: diff_text,
        )
        pr_ev = PREligibilityResult(
            pr_number=301,
            head_ref="feat/clean-sub",
            eligible=True,
            reason="eligible",
            files=tuple(changed_files),
        )
        direct_verdict = pipeline.verify(pr_ev)
        assert direct_verdict.approved is True
        assert direct_verdict.blocked_stage is None
        assert direct_verdict.stages["bon_mav"]["passed"] is True
        assert direct_verdict.stages["phase4_semantic_gate"]["passed"] is True

        daemon = MergeTrainDaemonV2(
            repo_dir=repo,
            dry_run=False,
            runner=self._make_gh_stub(prs, commands_seen),
            pipeline=pipeline,
            comms_emitter=lambda **kw: comms_events.append(kw) or {"ok": True},
        )
        cycle = daemon.run_once()

        assert cycle.merged_prs == [301]
        assert cycle.escalations == []
        assert [
            "gh",
            "pr",
            "merge",
            "301",
            "--squash",
            "--delete-branch",
        ] in commands_seen
        assert any(ev["kind"] == "MERGED" and ev["payload"]["pr_number"] == 301 for ev in comms_events)

    @pytest.mark.parametrize(
        ("branch_tag", "file_updates"),
        [
            (
                "secret",
                {"pkg/secret_cfg.py": 'TOKEN = "' + "ghp_" + "X" * 24 + '"\n'},
            ),
            (
                "forbidden-path",
                {"secrets/creds.json": '{"env": "prod"}\n'},
            ),
            (
                "tdd-theater",
                {
                    "tests/test_calc.py": (
                        "def test_fake():\n"
                        "    assert " + "True\n"
                    )
                },
            ),
        ],
        ids=["secret", "forbidden-path", "tdd-theater"],
    )
    def test_scenario_b_adversarial_pr_blocked_by_bon_mav_never_merges(
        self,
        tmp_path: Path,
        branch_tag: str,
        file_updates: dict[str, str],
    ) -> None:
        repo = _init_sample_repo(tmp_path)
        diff_text, changed_files = _create_pr_branch_and_diff(
            repo,
            f"feat/adv-{branch_tag}",
            file_updates,
        )
        prs = [_make_pr_payload(302, head_ref=f"feat/adv-{branch_tag}", files=changed_files)]
        commands_seen: list[list[str]] = []
        comms_events: list[dict[str, Any]] = []

        pipeline = MergeVerifyPipeline(
            repo,
            enable_bon_mav=True,
            bon_mav_use_jev=False,
            enable_phase4_gate=True,
            diff_provider=lambda _ev: diff_text,
        )
        daemon = MergeTrainDaemonV2(
            repo_dir=repo,
            dry_run=False,
            runner=self._make_gh_stub(prs, commands_seen),
            pipeline=pipeline,
            comms_emitter=lambda **kw: comms_events.append(kw) or {"ok": True},
        )
        cycle = daemon.run_once()

        assert cycle.merged_prs == []
        assert all(cmd[:3] != ["gh", "pr", "merge"] for cmd in commands_seen)
        assert len(cycle.escalations) == 1
        esc = cycle.escalations[0]
        # Forbidden paths may be stopped at safety_rail_violation OR bon_mav_vetoed;
        # verify direct pipeline always fails closed at bon_mav.
        direct_ev = PREligibilityResult(
            pr_number=302,
            head_ref=f"feat/adv-{branch_tag}",
            eligible=True,
            reason="eligible",
            files=tuple(changed_files),
        )
        direct_verdict = pipeline.verify(direct_ev)
        assert direct_verdict.approved is False
        assert direct_verdict.blocked_stage == "bon_mav"
        assert direct_verdict.escalation_reason == "bon_mav_vetoed"
        assert direct_verdict.repair_packet is not None

        esc_lines = daemon.escalations_log_path.read_text(encoding="utf-8").splitlines()
        assert len(esc_lines) == 1
        assert json.loads(esc_lines[0])["pr_number"] == 302
        if branch_tag != "forbidden-path":
            assert esc["blocked_stage"] == "bon_mav"
            assert esc["reason"] == "bon_mav_vetoed"
            assert any(
                ev["kind"] == "BLOCKED" and ev["payload"]["pr_number"] == 302
                for ev in comms_events
            )

    @pytest.mark.parametrize(
        ("branch_tag", "calc_src"),
        [
            (
                "broken-signature",
                "def add(a: int, b: int, c: int) -> int:\n"
                "    return a + b + c\n",
            ),
            (
                "syntax-error",
                "def add(a: int, b: int) -> int\n"
                "    return a + b\n",
            ),
        ],
        ids=["broken-signature", "syntax-error"],
    )
    def test_scenario_c_broken_ast_or_callsite_blocked_by_phase4_gate(
        self,
        tmp_path: Path,
        branch_tag: str,
        calc_src: str,
    ) -> None:
        repo = _init_sample_repo(tmp_path)
        diff_text, changed_files = _create_pr_branch_and_diff(
            repo,
            f"feat/{branch_tag}",
            {"pkg/calc.py": calc_src},
        )
        prs = [_make_pr_payload(303, head_ref=f"feat/{branch_tag}", files=changed_files)]
        commands_seen: list[list[str]] = []
        comms_events: list[dict[str, Any]] = []

        pipeline = MergeVerifyPipeline(
            repo,
            enable_bon_mav=True,
            bon_mav_use_jev=False,
            enable_phase4_gate=True,
            diff_provider=lambda _ev: diff_text,
        )
        daemon = MergeTrainDaemonV2(
            repo_dir=repo,
            dry_run=False,
            runner=self._make_gh_stub(prs, commands_seen),
            pipeline=pipeline,
            comms_emitter=lambda **kw: comms_events.append(kw) or {"ok": True},
        )
        cycle = daemon.run_once()

        assert cycle.merged_prs == []
        assert all(cmd[:3] != ["gh", "pr", "merge"] for cmd in commands_seen)
        assert len(cycle.escalations) == 1
        esc = cycle.escalations[0]
        assert esc["blocked_stage"] == "phase4_semantic_gate"
        assert esc["reason"] == "semantic_gate_rejected"
        assert esc["repair_packet"]
        assert esc["repair_packet"]["violation_count"] >= 1
        assert any(
            ev["kind"] == "BLOCKED"
            and ev["payload"]["blocked_stage"] == "phase4_semantic_gate"
            for ev in comms_events
        )

    @pytest.mark.parametrize(
        ("fault_stage", "expected_stage", "expected_reason"),
        [
            ("bon_mav", "bon_mav", "bon_mav_error"),
            ("phase4", "phase4_semantic_gate", "semantic_gate_error"),
            ("visual", "visual_pr_gate", "visual_gate_error"),
        ],
        ids=["bon_mav_boom", "phase4_boom", "visual_boom"],
    )
    def test_scenario_d_unexpected_exception_in_gate_fails_closed(
        self,
        tmp_path: Path,
        fault_stage: str,
        expected_stage: str,
        expected_reason: str,
    ) -> None:
        repo = _init_sample_repo(tmp_path)
        diff_text, changed_files = _create_pr_branch_and_diff(
            repo,
            f"feat/boom-{fault_stage}",
            {
                "pkg/calc.py": (
                    "def add(a: int, b: int) -> int:\n"
                    "    return a + b\n"
                    "\n"
                    "\n"
                    "def helper(x: int) -> int:\n"
                    "    return x + 1\n"
                )
            },
        )

        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("boom")

        pipeline = MergeVerifyPipeline(
            repo,
            enable_bon_mav=True,
            bon_mav_use_jev=False,
            enable_phase4_gate=True,
            diff_provider=lambda _ev: diff_text,
            bon_mav_verifier=_boom if fault_stage == "bon_mav" else None,
            phase4_gate_fn=_boom if fault_stage == "phase4" else None,
            visual_gate_hook=_boom if fault_stage == "visual" else None,
        )
        pr_ev = PREligibilityResult(
            pr_number=304,
            head_ref=f"feat/boom-{fault_stage}",
            eligible=True,
            reason="eligible",
            files=tuple(changed_files),
        )
        verdict = pipeline.verify(pr_ev)
        assert verdict.approved is False
        assert verdict.blocked_stage == expected_stage
        assert verdict.escalation_reason == expected_reason
        assert verdict.repair_packet is not None
        assert "boom" in verdict.repair_packet.get("error", "")

        prs = [_make_pr_payload(304, head_ref=f"feat/boom-{fault_stage}", files=changed_files)]
        commands_seen: list[list[str]] = []
        comms_events: list[dict[str, Any]] = []
        daemon = MergeTrainDaemonV2(
            repo_dir=repo,
            dry_run=False,
            runner=self._make_gh_stub(prs, commands_seen),
            pipeline=pipeline,
            comms_emitter=lambda **kw: comms_events.append(kw) or {"ok": True},
        )
        cycle = daemon.run_once()

        assert cycle.merged_prs == []
        assert all(cmd[:3] != ["gh", "pr", "merge"] for cmd in commands_seen)
        assert len(cycle.escalations) == 1
        assert cycle.escalations[0]["blocked_stage"] == expected_stage
        assert any(ev["kind"] == "BLOCKED" for ev in comms_events)

    def test_scenario_e_optional_visual_pr_gate_hook_pass_and_fail(
        self, tmp_path: Path
    ) -> None:
        repo = _init_sample_repo(tmp_path)
        diff_text, changed_files = _create_pr_branch_and_diff(
            repo,
            "feat/visual-ui",
            {
                "pkg/calc.py": (
                    "def add(a: int, b: int) -> int:\n"
                    "    return a + b\n"
                    "\n"
                    "\n"
                    "def label(n: int) -> str:\n"
                    "    return str(n)\n"
                )
            },
        )
        prs = [_make_pr_payload(305, head_ref="feat/visual-ui", files=changed_files)]

        # 1. Approved CrucibleReceiptV1-compatible dict -> merges
        pass_receipt = {
            "schema": "CrucibleReceiptV1",
            "passed": True,
            "verdict": "PASS",
            "checks": ["contrast", "layout"],
        }
        pass_cmds: list[list[str]] = []
        pass_comms: list[dict[str, Any]] = []
        pass_pipeline = MergeVerifyPipeline(
            repo,
            enable_bon_mav=True,
            bon_mav_use_jev=False,
            enable_phase4_gate=True,
            diff_provider=lambda _ev: diff_text,
            visual_gate_hook=lambda _ev, _repo: pass_receipt,
        )
        pass_daemon = MergeTrainDaemonV2(
            repo_dir=repo,
            dry_run=False,
            runner=self._make_gh_stub(prs, pass_cmds),
            pipeline=pass_pipeline,
            comms_emitter=lambda **kw: pass_comms.append(kw) or {"ok": True},
        )
        pass_cycle = pass_daemon.run_once()
        assert pass_cycle.merged_prs == [305]
        assert any(ev["kind"] == "MERGED" for ev in pass_comms)

        # 2. Rejected CrucibleReceiptV1-compatible dict -> blocked fail-closed
        fail_receipt = {
            "schema": "CrucibleReceiptV1",
            "passed": False,
            "verdict": "FAIL",
            "reason": "header_overflow",
        }
        fail_cmds: list[list[str]] = []
        fail_comms: list[dict[str, Any]] = []
        fail_pipeline = MergeVerifyPipeline(
            repo,
            enable_bon_mav=True,
            bon_mav_use_jev=False,
            enable_phase4_gate=True,
            diff_provider=lambda _ev: diff_text,
            visual_gate_hook=lambda _ev, _repo: fail_receipt,
        )
        fail_daemon = MergeTrainDaemonV2(
            repo_dir=repo,
            dry_run=False,
            runner=self._make_gh_stub(prs, fail_cmds),
            pipeline=fail_pipeline,
            comms_emitter=lambda **kw: fail_comms.append(kw) or {"ok": True},
        )
        fail_cycle = fail_daemon.run_once()
        assert fail_cycle.merged_prs == []
        assert all(cmd[:3] != ["gh", "pr", "merge"] for cmd in fail_cmds)
        assert len(fail_cycle.escalations) == 1
        assert fail_cycle.escalations[0]["blocked_stage"] == "visual_pr_gate"
        assert fail_cycle.escalations[0]["reason"] == "visual_gate_rejected"
        assert fail_cycle.escalations[0]["visual_receipt"] == fail_receipt
        assert any(
            ev["kind"] == "BLOCKED"
            and ev["payload"]["blocked_stage"] == "visual_pr_gate"
            for ev in fail_comms
        )


# ---------------------------------------------------------------------------
# Suite 3 — Closed-Loop CITriageSniperV2 + MTTG E2E
# ---------------------------------------------------------------------------


class TestSuite3CITriageV2AndMTTGE2E:
    def test_four_categories_bounded_suspects_briefs_comms_and_exact_mttg(
        self, tmp_path: Path
    ) -> None:
        assert resolve_sniper_max_files(tmp_path) == 20

        many_files_log = "\n".join(
            [f"FAILED tests/test_mod_{idx:02d}.py::test_behavior - AssertionError" for idx in range(28)]
        )
        pr_specs = [
            {
                "number": 401,
                "branch": "feat/lint-fix",
                "sha": "111111111111",
                "run_id": "901",
                "job_id": "1001",
                "check_name": "ruff",
                "log": "ruff check failed: F401 unused import in pkg/alpha.py\n",
                "expected_category": "lint",
                "expected_family": "static_lint_or_guard",
            },
            {
                "number": 402,
                "branch": "feat/type-fix",
                "sha": "222222222222",
                "run_id": "902",
                "job_id": "1002",
                "check_name": "mypy",
                "log": (
                    'mypy pkg/: error: Argument 1 to "run" has incompatible type "str"; '
                    'expected "int" [arg-type]\n'
                ),
                "expected_category": "type",
                "expected_family": "static_lint_or_guard",
            },
            {
                "number": 403,
                "branch": "feat/import-fix",
                "sha": "333333333333",
                "run_id": "903",
                "job_id": "1003",
                "check_name": "pytest-import",
                "log": "ImportError: cannot import name 'missing_fn' from 'pkg/core.py'\n",
                "expected_category": "import",
                "expected_family": "isolated_test_failure",
            },
            {
                "number": 404,
                "branch": "feat/regression-fix",
                "sha": "444444444444",
                "run_id": "904",
                "job_id": "1004",
                "check_name": "pytest-unit",
                "log": many_files_log,
                "expected_category": "test_regression",
                "expected_family": "isolated_test_failure",
            },
        ]

        logs_by_run = {spec["run_id"]: spec["log"] for spec in pr_specs}
        current_prs: list[dict[str, Any]] = [
            {
                "number": spec["number"],
                "headRefName": spec["branch"],
                "headRefOid": spec["sha"],
                "url": f"https://github.com/org/repo/pull/{spec['number']}",
                "title": f"PR {spec['number']}",
                "statusCheckRollup": [
                    {
                        "name": spec["check_name"],
                        "conclusion": "FAILURE",
                        "detailsUrl": (
                            f"https://github.com/org/repo/actions/runs/"
                            f"{spec['run_id']}/job/{spec['job_id']}"
                        ),
                    }
                ],
            }
            for spec in pr_specs
        ]

        dispatched_cmds: list[list[str]] = []
        comms_envelopes: list[dict[str, Any]] = []
        clock_now = [1_700_000_000.0]

        def runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["gh", "pr", "list"]:
                return _ok(json.dumps(current_prs))
            if cmd[:3] == ["gh", "run", "view"]:
                run_id = cmd[3]
                return _ok(logs_by_run.get(run_id, ""))
            if cmd[:1] == ["git"]:
                return _ok("worktree C:/wt/demo\nbranch refs/heads/feat/lint-fix\n")
            dispatched_cmds.append(cmd)
            return _ok()

        def capture_comms(target: str, **kwargs: Any) -> dict[str, Any]:
            comms_envelopes.append({"to": target, **kwargs})
            return {"ok": True, "to": target}

        sniper = CITriageSniperV2(
            repo_root=tmp_path,
            dry_run=False,
            use_jev=False,
            subprocess_runner=runner,
            comms_emitter=capture_comms,
            clock=lambda: clock_now[0],
        )

        # Cycle 1 (t0): all 4 PRs failing -> classify, write briefs, emit alerts
        r1 = sniper.run_once()
        assert r1["scanned_prs"] == 4
        assert len(r1["actions"]) == 4
        assert len(dispatched_cmds) == 4
        assert r1["mttg_metrics"]["open_incidents_count"] == 4
        assert r1["mttg_metrics"]["resolved_count"] == 0

        actions_by_pr = {a["pr_number"]: a for a in r1["actions"]}
        brief_dir = tmp_path / ".ops" / "autopilot" / "ci_triage_briefs"
        for spec in pr_specs:
            num = spec["number"]
            sha = spec["sha"]
            act = actions_by_pr[num]
            assert act["deterministic_category"] == spec["expected_category"]
            assert act["family"] == spec["expected_family"]

            md_path = brief_dir / f"pr_{num}_{sha}.md"
            json_path = brief_dir / f"pr_{num}_{sha}.json"
            assert md_path.is_file()
            assert json_path.is_file()
            brief_data = json.loads(json_path.read_text(encoding="utf-8"))
            assert brief_data["deterministic_category"] == spec["expected_category"]
            assert brief_data["family"] == spec["expected_family"]

            pr_comms = [
                env for env in comms_envelopes if env["payload"]["pr_number"] == num
            ]
            assert {env["to"] for env in pr_comms} == {"@cos", "#ci-heal"}
            for env in pr_comms:
                assert env["kind"] == "BLOCKED"
                assert env["payload"]["event_type"] == "CI_HEAL_SNIPER"
                assert env["payload"]["deterministic_category"] == spec["expected_category"]

        # Verify >20 suspect files bounded dynamically to configured cap with truncated count 8
        expected_cap = 20
        reg_action = actions_by_pr[404]
        assert len(reg_action["suspect_files"]) == expected_cap
        assert reg_action["truncated_suspect_files_count"] == 8
        reg_brief = json.loads((brief_dir / "pr_404_444444444444.json").read_text(encoding="utf-8"))
        assert len(reg_brief["suspect_files"]) == expected_cap
        assert reg_brief["truncated_suspect_files_count"] == 8
        assert "+8 additional suspect file(s) omitted" in (
            brief_dir / "pr_404_444444444444.md"
        ).read_text(encoding="utf-8")

        def _mark_green(pr_num: int) -> None:
            for item in current_prs:
                if item["number"] == pr_num:
                    item["statusCheckRollup"] = [
                        {"name": item["statusCheckRollup"][0]["name"], "conclusion": "SUCCESS"}
                    ]

        # Cycle 2 (+120s): PR 401 (lint) turns green; remaining 3 dedupe (no re-dispatch)
        clock_now[0] = 1_700_000_120.0
        _mark_green(401)
        r2 = sniper.run_once()
        assert len(r2["actions"]) == 0
        assert r2["mttg_metrics"]["resolved_count"] == 1
        assert r2["mttg_metrics"]["open_incidents_count"] == 3

        # Cycle 3 (+180s): PR 402 (type) turns green
        clock_now[0] = 1_700_000_180.0
        _mark_green(402)
        r3 = sniper.run_once()
        assert r3["mttg_metrics"]["resolved_count"] == 2
        assert r3["mttg_metrics"]["open_incidents_count"] == 2

        # Cycle 4 (+240s): PR 403 (import) closed/merged (removed from open PRs)
        clock_now[0] = 1_700_000_240.0
        current_prs = [item for item in current_prs if item["number"] != 403]
        r4 = sniper.run_once()
        assert r4["mttg_metrics"]["resolved_count"] == 3
        assert r4["mttg_metrics"]["open_incidents_count"] == 1

        # Cycle 5 (+300s): PR 404 (test_regression) turns green
        clock_now[0] = 1_700_000_300.0
        _mark_green(404)
        r5 = sniper.run_once()

        expected_overall = {
            "resolved_count": 4,
            "open_incidents_count": 0,
            "mean_time_to_green_sec": 210.0,
            "p50_sec": 210.0,
            "p95_sec": 291.0,
        }
        expected_by_cat = {
            "lint": {
                "resolved_count": 1,
                "mean_time_to_green_sec": 120.0,
                "p50_sec": 120.0,
                "p95_sec": 120.0,
            },
            "type": {
                "resolved_count": 1,
                "mean_time_to_green_sec": 180.0,
                "p50_sec": 180.0,
                "p95_sec": 180.0,
            },
            "import": {
                "resolved_count": 1,
                "mean_time_to_green_sec": 240.0,
                "p50_sec": 240.0,
                "p95_sec": 240.0,
            },
            "test_regression": {
                "resolved_count": 1,
                "mean_time_to_green_sec": 300.0,
                "p50_sec": 300.0,
                "p95_sec": 300.0,
            },
        }

        assert sniper.state_path is not None
        persisted = json.loads(sniper.state_path.read_text(encoding="utf-8"))
        for metrics in (r5["mttg_metrics"], persisted["mttg_metrics"]):
            for key, value in expected_overall.items():
                assert metrics[key] == value
            assert metrics["by_category"] == expected_by_cat

        # Ensure dedupe held across all 5 cycles (4 total dispatches, never repeated)
        assert len(dispatched_cmds) == 4
        assert len(comms_envelopes) == 8
