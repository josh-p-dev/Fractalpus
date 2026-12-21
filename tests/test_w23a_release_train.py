"""Deterministic tests for the W23a release train FSM, attestation, CLI, and workflow."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import zipfile

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.release_train import (
    ReleaseState,
    ReleaseTrainConfig,
    ReleaseTrainController,
    ReleaseTrainResult,
    _check_markdown_fences,
    _sha256_file,
    _verify_wheel_zero_runtime_deps,
    build_dry_run_plan,
    main as release_train_main,
    validate_semver,
)
from fractalpus.train_autopilot import (
    CommandResult,
    release_cut,
    release_publish,
    release_run,
    release_verify,
)
from scripts import merge_train


def _make_repo_skeleton(root: Path, version: str = "1.0.0", changelog: str | None = None) -> None:
    """Create minimal pyproject.toml, plugin.json, README.md, and CHANGELOG.md."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "fractalpus"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    (root / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": version}, indent=2) + "\n",
        encoding="utf-8",
    )
    (root / "README.md").write_text("# Fractalpus\n\n```bash\necho ok\n```\n", encoding="utf-8")
    if changelog is None:
        changelog = (
            "# Changelog\n\n"
            "## [Unreleased]\n\n"
            "## [1.12.0] - 2026-12-21\n\n"
            "### Added\n- Release train.\n"
        )
    (root / "CHANGELOG.md").write_text(changelog, encoding="utf-8")


def _write_fake_artifacts(dist_dir: Path, version: str = "1.12.0") -> tuple[Path, Path]:
    """Write deterministic minimal wheel (valid zip + METADATA) and sdist into dist_dir."""
    dist_dir.mkdir(parents=True, exist_ok=True)
    whl = dist_dir / f"fractalpus-{version}-py3-none-any.whl"
    sdist = dist_dir / f"fractalpus-{version}.tar.gz"
    with zipfile.ZipFile(whl, "w") as zf:
        zf.writestr(
            f"fractalpus-{version}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: fractalpus\nVersion: {version}\n\nZero-dep wheel.\n",
        )
    sdist.write_bytes(b"fake-sdist-bytes-for-digest-check")
    return whl, sdist


class RecordingRunner:
    """Deterministic CommandRunner that records calls and simulates build/git."""

    def __init__(
        self,
        *,
        dist_dir: Path,
        version: str = "1.12.0",
        commit_sha: str = "abc123def456",
        fail_on: str | None = None,
    ) -> None:
        self.dist_dir = dist_dir
        self.version = version
        self.commit_sha = commit_sha
        self.fail_on = fail_on
        self.commands: list[tuple[list[str], str | None]] = []

    def __call__(self, cmd: list[str], cwd: str | None = None) -> CommandResult:
        self.commands.append((list(cmd), cwd))
        joined = " ".join(cmd)
        if self.fail_on and self.fail_on in joined:
            return CommandResult(returncode=1, stdout="", stderr=f"forced failure: {self.fail_on}")
        if cmd[:3] == ["git", "rev-parse", "--verify"]:
            return CommandResult(returncode=0, stdout=f"{self.commit_sha}\n", stderr="")
        if cmd[:3] == ["git", "worktree", "add"]:
            wt_path = Path(cmd[cmd.index("--detach") + 1] if "--detach" in cmd else cmd[-2])
            _make_repo_skeleton(wt_path)
            return CommandResult(returncode=0, stdout="", stderr="")
        if cmd[:3] == ["git", "worktree", "remove"]:
            return CommandResult(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["git", "log"]:
            return CommandResult(returncode=0, stdout="- Add release train (deadbeef)\n", stderr="")
        if len(cmd) >= 3 and cmd[1] == "-m" and cmd[2] == "build":
            _write_fake_artifacts(self.dist_dir, self.version)
            return CommandResult(returncode=0, stdout="Successfully built", stderr="")
        if len(cmd) >= 3 and cmd[1] == "-m" and cmd[2] == "venv":
            return CommandResult(returncode=0, stdout="", stderr="")
        if "pip" in cmd and "install" in cmd:
            return CommandResult(returncode=0, stdout="Successfully installed", stderr="")
        if "--version" in cmd:
            return CommandResult(returncode=0, stdout=f"fractalpus {self.version}\n", stderr="")
        return CommandResult(returncode=0, stdout="ok", stderr="")


def test_validate_semver_accepts_strict_and_rejects_malformed() -> None:
    assert validate_semver("0.0.1") == "0.0.1"
    assert validate_semver("1.12.0") == "1.12.0"
    for bad in ("v1.12.0", "1.12", "1.12.0-rc.1", "../1.0.0", "01.2.3", ""):
        with pytest.raises(ValueError, match="Invalid semver"):
            validate_semver(bad)


def test_fsm_transitions_full_dry_run(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    dist = tmp_path / "dist"
    _make_repo_skeleton(repo)
    runner = RecordingRunner(dist_dir=dist, version="1.12.0")
    cfg = ReleaseTrainConfig(version="1.12.0", repo_root=repo, dist_dir=dist, dry_run=True)
    ctrl = ReleaseTrainController(cfg, runner=runner)

    assert ctrl.state == ReleaseState.INIT
    res = ctrl.run()

    assert isinstance(res, ReleaseTrainResult)
    assert res.ok is True
    assert res.state == ReleaseState.DONE.value
    assert res.tag == "v1.12.0"
    assert res.release_branch == "release/v1.12.0"
    assert res.rollback_receipt_path is None
    assert res.error is None

    event_states = [e["state"] for e in res.events]
    assert event_states == [
        ReleaseState.BRANCH_CUT.value,
        ReleaseState.VERSION_BUMP.value,
        ReleaseState.BUILD_AND_ATTEST.value,
        ReleaseState.COLD_CANARY.value,
        ReleaseState.TAG_AND_PUBLISH.value,
        ReleaseState.DONE.value,
    ]

    # Dry-run must use detached worktree and never tag or push.
    assert any("--detach" in cmd for cmd, _ in runner.commands)
    assert not any(cmd[:2] == ["git", "tag"] for cmd, _ in runner.commands)
    assert not any(cmd[:2] == ["git", "push"] for cmd, _ in runner.commands)


def test_execute_mode_creates_branch_tag_and_pushes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    dist = tmp_path / "dist"
    _make_repo_skeleton(repo)
    runner = RecordingRunner(dist_dir=dist, version="1.12.0")
    cfg = ReleaseTrainConfig(
        version="1.12.0",
        repo_root=repo,
        dist_dir=dist,
        dry_run=False,
        skip_canary=True,
    )
    ctrl = ReleaseTrainController(cfg, runner=runner)
    res = ctrl.run()

    assert res.ok is True
    assert res.state == ReleaseState.DONE.value
    assert any(
        cmd[:4] == ["git", "worktree", "add", "-b"] and cmd[4] == "release/v1.12.0"
        for cmd, _ in runner.commands
    )
    assert any(cmd[:4] == ["git", "tag", "-a", "v1.12.0"] for cmd, _ in runner.commands)
    assert any(
        cmd == ["git", "push", "--atomic", "origin", "release/v1.12.0", "refs/tags/v1.12.0"]
        for cmd, _ in runner.commands
    )
    assert res.canary_receipt == {"skipped": True, "ok": True, "checks": []}


def test_sync_versions_and_draft_notes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _make_repo_skeleton(
        repo,
        version="1.0.0",
        changelog="# Changelog\n\n## [Unreleased]\n\n## [1.0.0] - 2026-01-01\n",
    )
    runner = RecordingRunner(dist_dir=tmp_path / "dist", version="1.12.0")

    # Without draft_notes, missing CHANGELOG section fails closed.
    ctrl_fail = ReleaseTrainController(
        ReleaseTrainConfig(version="1.12.0", repo_root=repo, draft_notes=False),
        runner=runner,
    )
    with pytest.raises(ValueError, match=r"missing '## \[1\.12\.0\]'"):
        ctrl_fail.sync_versions()

    # With draft_notes=True, section is drafted under ## [Unreleased].
    ctrl_ok = ReleaseTrainController(
        ReleaseTrainConfig(version="1.12.0", repo_root=repo, draft_notes=True),
        runner=runner,
    )
    info = ctrl_ok.sync_versions()
    assert info == {"version": "1.12.0", "notes_drafted": True}
    assert 'version = "1.12.0"' in (repo / "pyproject.toml").read_text(encoding="utf-8")
    assert json.loads((repo / "plugin.json").read_text(encoding="utf-8"))["version"] == "1.12.0"
    changelog = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "## [Unreleased]" in changelog
    assert "## [1.12.0]" in changelog
    assert changelog.index("## [Unreleased]") < changelog.index("## [1.12.0]")


def test_build_and_attest_sha256sums_and_slsa_provenance_parity(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    dist = tmp_path / "dist"
    _make_repo_skeleton(repo, version="1.12.0")
    runner = RecordingRunner(dist_dir=dist, version="1.12.0")
    ctrl = ReleaseTrainController(
        ReleaseTrainConfig(version="1.12.0", repo_root=repo, dist_dir=dist),
        runner=runner,
    )
    ctrl.commit_sha = "abc123def456"
    prov = ctrl.build_and_attest()

    assert ctrl.state == ReleaseState.BUILD_AND_ATTEST
    assert ctrl.sha256sums_path is not None
    assert ctrl.provenance_path is not None

    sha_path = Path(ctrl.sha256sums_path)
    prov_path = Path(ctrl.provenance_path)
    assert sha_path.name == "SHA256SUMS.txt"
    assert prov_path.name == "fractalpus-1.12.0-provenance.json"

    sums_map: dict[str, str] = {}
    for line in sha_path.read_text(encoding="utf-8").splitlines():
        digest, name = line.split("  ")
        sums_map[name] = digest

    loaded = json.loads(prov_path.read_text(encoding="utf-8"))
    assert loaded == prov
    assert loaded["_type"] == "https://in-toto.io/Statement/v1"
    assert loaded["predicateType"] == "https://slsa.dev/provenance/v1"
    assert loaded["predicate"]["buildDefinition"]["externalParameters"]["version"] == "1.12.0"
    assert loaded["predicate"]["buildDefinition"]["externalParameters"]["commit_sha"] == "abc123def456"
    assert loaded["predicate"]["receipts"]["zero_runtime_dependencies"] is True

    expected_names = {
        "fractalpus-1.12.0-py3-none-any.whl",
        "fractalpus-1.12.0.tar.gz",
    }
    assert set(sums_map.keys()) == expected_names
    subjects = {s["name"]: s["digest"]["sha256"] for s in loaded["subject"]}
    assert set(subjects.keys()) == expected_names
    for name in expected_names:
        actual = _sha256_file(dist / name)
        assert actual == hashlib.sha256((dist / name).read_bytes()).hexdigest()
        assert sums_map[name] == actual
        assert subjects[name] == actual


def test_fail_closed_rollback_receipt_written_on_gate_failure(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    dist = tmp_path / "dist"
    _make_repo_skeleton(repo, version="1.12.0")
    runner = RecordingRunner(dist_dir=dist, version="1.12.0", fail_on="-m build")
    ctrl = ReleaseTrainController(
        ReleaseTrainConfig(version="1.12.0", repo_root=repo, dist_dir=dist, dry_run=True),
        runner=runner,
    )
    res = ctrl.run()

    assert res.ok is False
    assert res.state == ReleaseState.ROLLED_BACK.value
    assert res.rollback_receipt_path is not None
    receipt_path = Path(res.rollback_receipt_path)
    assert receipt_path.name == "release_rollback_receipt.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["failed_state"] == ReleaseState.VERSION_BUMP.value
    assert receipt["version"] == "1.12.0"
    assert receipt["tag"] == "v1.12.0"
    assert "Package build failed" in receipt["error"]


def test_check_markdown_fences_detects_unbalanced(tmp_path: Path) -> None:
    good = tmp_path / "good.md"
    good.write_text("```python\nx = 1\n```\n", encoding="utf-8")
    assert _check_markdown_fences(good)["balanced"] is True

    bad = tmp_path / "bad.md"
    bad.write_text("```python\nx = 1\n", encoding="utf-8")
    assert _check_markdown_fences(bad)["balanced"] is False


def test_cold_canary_runs_smoke_commands_and_fails_closed(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    whl, _ = _write_fake_artifacts(dist, "1.12.0")
    runner = RecordingRunner(dist_dir=dist, version="1.12.0")
    ctrl = ReleaseTrainController(
        ReleaseTrainConfig(version="1.12.0", repo_root=tmp_path, dist_dir=dist),
        runner=runner,
    )
    ctrl.artifacts = [str(whl)]
    receipt = ctrl.run_cold_canary()
    assert receipt["skipped"] is False
    assert receipt["ok"] is True
    assert len(receipt["checks"]) == 4
    assert ctrl.state == ReleaseState.COLD_CANARY

    fail_runner = RecordingRunner(dist_dir=dist, version="1.12.0", fail_on="doctor --json")
    ctrl_fail = ReleaseTrainController(
        ReleaseTrainConfig(version="1.12.0", repo_root=tmp_path, dist_dir=dist),
        runner=fail_runner,
    )
    ctrl_fail.artifacts = [str(whl)]
    with pytest.raises(RuntimeError, match="Canary check failed"):
        ctrl_fail.run_cold_canary()


def test_train_autopilot_release_wrappers(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    dist = tmp_path / "dist"
    _make_repo_skeleton(repo, version="1.12.0")
    runner = RecordingRunner(dist_dir=dist, version="1.12.0")

    r_cut = release_cut("1.12.0", repo_root=repo, dry_run=True, runner=runner)
    assert r_cut.ok is True
    assert r_cut.state == ReleaseState.BRANCH_CUT.value

    r_ver = release_verify(
        "1.12.0",
        repo_root=repo,
        dist_dir=dist,
        dry_run=True,
        skip_canary=True,
        runner=runner,
    )
    assert r_ver.ok is True
    assert r_ver.state == ReleaseState.COLD_CANARY.value

    r_pub = release_publish("1.12.0", repo_root=repo, dist_dir=dist, dry_run=True, runner=runner)
    assert r_pub.ok is True
    assert r_pub.state == ReleaseState.TAG_AND_PUBLISH.value

    r_all = release_run(
        "1.12.0",
        repo_root=repo,
        dist_dir=dist,
        dry_run=True,
        skip_canary=True,
        runner=runner,
    )
    assert r_all.ok is True
    assert r_all.state == ReleaseState.DONE.value


@pytest.mark.parametrize(
    "subcmd",
    ["release", "release-cut", "release-verify", "release-publish"],
)
def test_merge_train_cli_parser_and_json_flag(subcmd: str, capsys: pytest.CaptureFixture[str]) -> None:
    parser = merge_train.build_parser()
    args = parser.parse_args([subcmd, "--version", "1.12.0", "--dry-run", "--json"])
    assert args.command == subcmd
    assert args.version == "1.12.0"
    assert args.dry_run is True
    assert args.json is True

    with pytest.raises(SystemExit) as exc:
        merge_train.build_parser().parse_args([subcmd, "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "--version" in out
    assert "--json" in out


def test_release_workflow_provenance_and_sha256sums_contract() -> None:
    wf_path = REPO_ROOT / ".github" / "workflows" / "release.yml"
    text = wf_path.read_text(encoding="utf-8")

    step_inspect = "- name: Inspect zero-dependency wheel and sdist"
    step_canary = "- name: Live isolated-venv wheel install & doctor gate"
    step_prov = "- name: Generate and verify SHA256SUMS and SLSA provenance manifest"
    step_publish = "- name: Publish GitHub Release"

    assert step_inspect in text
    assert step_canary in text
    assert step_prov in text
    assert step_publish in text

    assert text.index(step_canary) < text.index(step_prov) < text.index(step_publish)
    assert "SHA256SUMS.txt" in text
    assert "fractalpus-{version}-provenance.json" in text
    assert "Fail-closed verification of SHA256SUMS.txt" in text
    assert "Fail-closed verification of SLSA provenance manifest" in text
    assert "assert parsed_sums[p.name] == actual" in text
    assert "assert digest == parsed_sums[name] == disk_hashes[name]" in text

    prov_section = text[text.index(step_prov) : text.index(step_publish)]
    assert '["git", "rev-parse", "HEAD"]' in prov_section
    assert "COMMIT_SHA: ${{ github.sha }}" not in prov_section
    assert "GITHUB_SHA" not in prov_section
    assert 'os.environ.get("COMMIT_SHA"' not in prov_section


def test_verify_wheel_zero_runtime_deps_accepts_clean_and_rejects_deps(tmp_path: Path) -> None:
    clean_whl = tmp_path / "fractalpus-1.12.0-py3-none-any.whl"
    with zipfile.ZipFile(clean_whl, "w") as zf:
        zf.writestr(
            "fractalpus-1.12.0.dist-info/METADATA",
            "Metadata-Version: 2.1\n"
            "Name: fractalpus\n"
            "Version: 1.12.0\n"
            "Requires-Dist: pytest>=8; extra == 'dev'\n",
        )
    _verify_wheel_zero_runtime_deps(clean_whl)

    dirty_whl = tmp_path / "fractalpus-1.12.0-dirty-py3-none-any.whl"
    with zipfile.ZipFile(dirty_whl, "w") as zf:
        zf.writestr(
            "fractalpus-1.12.0.dist-info/METADATA",
            "Metadata-Version: 2.1\n"
            "Name: fractalpus\n"
            "Version: 1.12.0\n"
            "Requires-Dist: requests>=2.31\n",
        )
    with pytest.raises(RuntimeError, match="non-extra runtime dependencies"):
        _verify_wheel_zero_runtime_deps(dirty_whl)


def test_run_cold_canary_isolates_home_and_userprofile(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    whl, _ = _write_fake_artifacts(dist, "1.12.0")
    runner = RecordingRunner(dist_dir=dist, version="1.12.0")
    ctrl = ReleaseTrainController(
        ReleaseTrainConfig(version="1.12.0", repo_root=tmp_path, dist_dir=dist),
        runner=runner,
    )
    ctrl.artifacts = [str(whl)]

    captured_envs: list[dict[str, str] | None] = []
    orig_run_cmd = ctrl._run_cmd

    def spy_run_cmd(cmd, cwd=None, *, use_gh=False, timeout=None, env=None):
        if env is not None:
            captured_envs.append(env)
        return orig_run_cmd(cmd, cwd=cwd, use_gh=use_gh, timeout=timeout, env=env)

    ctrl._run_cmd = spy_run_cmd  # type: ignore[method-assign]
    receipt = ctrl.run_cold_canary()
    assert receipt["ok"] is True
    assert len(captured_envs) == 4
    for env in captured_envs:
        assert env is not None
        assert Path(env["HOME"]).name == "canary_home"
        assert Path(env["USERPROFILE"]).name == "canary_home"
        assert env["HOME"] == env["USERPROFILE"]


def test_publish_tag_atomic_push_failure_rolls_back_refs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    dist = tmp_path / "dist"
    _make_repo_skeleton(repo, version="1.12.0")
    runner = RecordingRunner(
        dist_dir=dist,
        version="1.12.0",
        fail_on="git push --atomic",
    )
    ctrl = ReleaseTrainController(
        ReleaseTrainConfig(
            version="1.12.0",
            repo_root=repo,
            dist_dir=dist,
            dry_run=False,
            skip_canary=True,
        ),
        runner=runner,
    )
    res = ctrl.run()
    assert res.ok is False
    assert res.state == ReleaseState.ROLLED_BACK.value
    assert any(
        cmd == ["git", "push", "--atomic", "origin", "release/v1.12.0", "refs/tags/v1.12.0"]
        for cmd, _ in runner.commands
    )
    assert any(cmd == ["git", "tag", "-d", "v1.12.0"] for cmd, _ in runner.commands)
    assert any(cmd == ["git", "branch", "-D", "release/v1.12.0"] for cmd, _ in runner.commands)
    assert res.rollback_receipt_path is not None
    assert Path(res.rollback_receipt_path).exists()


def test_run_cmd_with_env_uses_default_runner(tmp_path: Path) -> None:
    import os

    ctrl = ReleaseTrainController(
        ReleaseTrainConfig(
            version="1.12.0",
            repo_root=tmp_path,
            dist_dir=tmp_path / "dist",
            dry_run=True,
        )
    )
    res = ctrl._run_cmd(
        [sys.executable, "-c", "import os; print(os.environ['FP_CANARY_TEST'])"],
        env={**os.environ, "FP_CANARY_TEST": "ok"},
    )
    assert res.returncode == 0
    assert "ok" in res.stdout


def test_dry_run_plan_is_deterministic_and_non_mutating(tmp_path: Path) -> None:
    def fail_if_called(cmd: list[str], cwd: str | None = None) -> CommandResult:
        raise AssertionError(f"dry_run_plan must not execute commands: {cmd}")

    cfg = ReleaseTrainConfig(
        version="1.12.0",
        repo_root=tmp_path,
        dist_dir=tmp_path / "dist",
        dry_run=True,
        skip_canary=True,
    )
    plan_from_ctrl = ReleaseTrainController(cfg, runner=fail_if_called).dry_run_plan()
    plan_from_helper = build_dry_run_plan(cfg)

    assert plan_from_ctrl == plan_from_helper
    assert plan_from_ctrl["dry_run"] is True
    assert plan_from_ctrl["mutates_state"] is False
    assert plan_from_ctrl["order"] == [
        "cut_branch",
        "sync_versions",
        "build_and_attest",
        "run_cold_canary",
        "publish_tag",
    ]
    assert len(plan_from_ctrl["gates"]) == 5
    canary_gate = next(g for g in plan_from_ctrl["gates"] if g["phase"] == "run_cold_canary")
    assert canary_gate["enabled"] is False


def test_release_train_cli_dry_run_json(capsys: pytest.CaptureFixture[str]) -> None:
    rc = release_train_main(["--version", "1.12.0", "--dry-run", "--json"])
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert "\n" not in out
    payload = json.loads(out)
    assert payload["version"] == "1.12.0"
    assert payload["tag"] == "v1.12.0"
    assert payload["mutates_state"] is False

    bad_rc = release_train_main(["--version", "bad", "--dry-run", "--json"])
    assert bad_rc == 2

