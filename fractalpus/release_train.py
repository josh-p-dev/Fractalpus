"""Pure-stdlib release train FSM, version sync, SLSA-style attestation, and cold canary."""

from __future__ import annotations

import argparse
import copy
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any
import zipfile

from fractalpus.train_autopilot import CommandResult, CommandRunner, _default_runner

SEMVER_RE = re.compile(r"^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)$")
PYPROJECT_VERSION_RE = re.compile(
    r'(^\[project\][\s\S]*?^version\s*=\s*")([^"]+)(")',
    re.MULTILINE,
)


class ReleaseState(str, Enum):
    """Finite state machine states for the release train."""

    INIT = "INIT"
    BRANCH_CUT = "BRANCH_CUT"
    VERSION_BUMP = "VERSION_BUMP"
    BUILD_AND_ATTEST = "BUILD_AND_ATTEST"
    COLD_CANARY = "COLD_CANARY"
    TAG_AND_PUBLISH = "TAG_AND_PUBLISH"
    DONE = "DONE"
    ROLLED_BACK = "ROLLED_BACK"


@dataclass
class ReleaseTrainConfig:
    """Configuration for a release train execution."""

    version: str
    base_ref: str = "origin/main"
    repo_root: Path = Path(".")
    dist_dir: Path | None = None
    dry_run: bool = True
    draft_notes: bool = False
    skip_canary: bool = False
    json_output: bool = False


@dataclass
class ReleaseTrainResult:
    """Structured result of a release train run."""

    ok: bool
    state: str
    version: str
    tag: str
    release_branch: str
    commit_sha: str
    artifacts: list[str] = field(default_factory=list)
    sha256sums_path: str | None = None
    provenance_path: str | None = None
    rollback_receipt_path: str | None = None
    canary_receipt: dict[str, Any] | None = None
    timings_ms: dict[str, float] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize the result to a JSON-compatible dictionary."""
        return asdict(self)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_semver(version: str) -> str:
    """Validate strict X.Y.Z semver and reject path-traversal or malformed strings."""
    if not isinstance(version, str) or not SEMVER_RE.fullmatch(version):
        raise ValueError(
            f"Invalid semver '{version}': expected strict 'X.Y.Z' (e.g. '1.12.0')."
        )
    return version


def _atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text using a sibling temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _check_markdown_fences(path: Path) -> dict[str, Any]:
    """Verify triple-backtick code fences are balanced in a Markdown file."""
    if not path.exists():
        return {"path": str(path), "exists": False, "balanced": True, "fence_count": 0}
    text = path.read_text(encoding="utf-8")
    fence_count = sum(
        1 for line in text.splitlines() if line.lstrip().startswith("```")
    )
    return {
        "path": str(path),
        "exists": True,
        "balanced": (fence_count % 2) == 0,
        "fence_count": fence_count,
    }


def _verify_wheel_zero_runtime_deps(wheel_path: Path) -> None:
    """Inspect wheel .dist-info/METADATA and fail closed on non-extra Requires-Dist."""
    with zipfile.ZipFile(wheel_path, "r") as zf:
        metadata_names = [
            name for name in zf.namelist() if name.endswith(".dist-info/METADATA")
        ]
        if not metadata_names:
            raise RuntimeError(f"Missing .dist-info/METADATA in {wheel_path.name}")
        metadata_text = zf.read(metadata_names[0]).decode("utf-8", errors="replace")
    runtime_deps: list[str] = []
    for line in metadata_text.splitlines():
        if line.lower().startswith("requires-dist:") and "extra ==" not in line:
            runtime_deps.append(line.split(":", 1)[1].strip())
    if runtime_deps:
        raise RuntimeError(
            f"Wheel {wheel_path.name} has non-extra runtime dependencies: {runtime_deps}"
        )


def _tail(text: str, max_lines: int = 12) -> str:
    lines = (text or "").splitlines()
    return "\n".join(lines[-max_lines:])


class ReleaseTrainController:
    """Orchestrates the release train FSM with rollback and attestation."""

    def __init__(
        self,
        config: ReleaseTrainConfig,
        runner: CommandRunner | None = None,
        gh_runner: CommandRunner | None = None,
    ) -> None:
        self.config = config
        self.runner: CommandRunner = runner or _default_runner
        self.gh_runner: CommandRunner = gh_runner or self.runner
        self.repo_root = Path(config.repo_root).resolve()
        self.dist_dir = (
            Path(config.dist_dir).resolve()
            if config.dist_dir is not None
            else (self.repo_root / "dist").resolve()
        )
        self.state: ReleaseState = ReleaseState.INIT
        self.tag: str = f"v{config.version}"
        self.release_branch: str = f"release/v{config.version}"
        self.commit_sha: str = ""
        self.worktree_path: Path | None = None
        self._created_branch: bool = False
        self._created_tag: bool = False
        self.artifacts: list[str] = []
        self.sha256sums_path: str | None = None
        self.provenance_path: str | None = None
        self.rollback_receipt_path: str | None = None
        self.canary_receipt: dict[str, Any] | None = None
        self.timings_ms: dict[str, float] = {}
        self.events: list[dict[str, Any]] = []

    def _record_event(self, phase: str, message: str, **extra: Any) -> None:
        entry: dict[str, Any] = {
            "timestamp": _utc_now_iso(),
            "state": self.state.value,
            "phase": phase,
            "message": message,
        }
        if extra:
            entry.update(extra)
        self.events.append(entry)

    def _run_cmd(
        self,
        cmd: list[str],
        cwd: Path | None = None,
        *,
        use_gh: bool = False,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
    ) -> CommandResult:
        exec_fn = self.gh_runner if use_gh else self.runner
        cwd_str = str(cwd) if cwd is not None else None
        if env is not None and exec_fn is _default_runner:
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=cwd_str,
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                return CommandResult(
                    returncode=124,
                    stdout="",
                    stderr=f"command timed out after {timeout}s: {exc}",
                )
            return CommandResult(
                returncode=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
            )
        if timeout is not None and exec_fn is _default_runner:
            return _default_runner(cmd, cwd_str, timeout=timeout)
        return exec_fn(cmd, cwd_str)

    def _active_root(self) -> Path:
        return self.worktree_path if self.worktree_path is not None else self.repo_root

    def _cleanup_worktree(self) -> None:
        if self.worktree_path is None:
            return
        wt_str = str(self.worktree_path)
        self._run_cmd(
            ["git", "worktree", "remove", "--force", wt_str],
            cwd=self.repo_root,
        )
        self.worktree_path = None

    def cut_branch(self) -> str:
        """Resolve base_ref and prepare an isolated release worktree without touching main."""
        validate_semver(self.config.version)
        rev = self._run_cmd(
            ["git", "rev-parse", "--verify", f"{self.config.base_ref}^{{commit}}"],
            cwd=self.repo_root,
        )
        if rev.returncode != 0 or not rev.stdout.strip():
            raise RuntimeError(
                f"Failed to resolve base_ref '{self.config.base_ref}': {rev.stderr.strip()}"
            )
        self.commit_sha = rev.stdout.strip()
        wt_dir = Path(tempfile.mkdtemp(prefix=f"fractalpus-rel-{self.config.version}-"))
        if self.config.dry_run:
            cmd = ["git", "worktree", "add", "--detach", str(wt_dir), self.commit_sha]
        else:
            cmd = [
                "git",
                "worktree",
                "add",
                "-b",
                self.release_branch,
                str(wt_dir),
                self.commit_sha,
            ]
        wt_res = self._run_cmd(cmd, cwd=self.repo_root)
        if wt_res.returncode != 0:
            shutil.rmtree(wt_dir, ignore_errors=True)
            raise RuntimeError(
                f"Failed to create isolated release worktree: {wt_res.stderr.strip()}"
            )
        self.worktree_path = wt_dir
        if not self.config.dry_run:
            self._created_branch = True
        self.state = ReleaseState.BRANCH_CUT
        self._record_event(
            "cut_branch",
            f"Prepared isolated worktree at {wt_dir} ({'dry-run detached' if self.config.dry_run else self.release_branch})",
            commit_sha=self.commit_sha,
        )
        return self.commit_sha

    def sync_versions(self) -> dict[str, Any]:
        """Atomically sync pyproject.toml and plugin.json versions and validate CHANGELOG.md."""
        version = validate_semver(self.config.version)
        root = self._active_root()

        pyproject_path = root / "pyproject.toml"
        if not pyproject_path.exists():
            raise FileNotFoundError(f"Missing pyproject.toml at {pyproject_path}")
        pyproject_text = pyproject_path.read_text(encoding="utf-8")
        new_pyproject, count = PYPROJECT_VERSION_RE.subn(
            rf"\g<1>{version}\g<3>",
            pyproject_text,
            count=1,
        )
        if count != 1:
            raise ValueError("Could not locate [project].version in pyproject.toml")
        _atomic_write_text(pyproject_path, new_pyproject)

        plugin_path = root / "plugin.json"
        if not plugin_path.exists():
            raise FileNotFoundError(f"Missing plugin.json at {plugin_path}")
        plugin_data = json.loads(plugin_path.read_text(encoding="utf-8"))
        plugin_data["version"] = version
        _atomic_write_text(
            plugin_path,
            json.dumps(plugin_data, indent=2, ensure_ascii=False) + "\n",
        )

        changelog_path = root / "CHANGELOG.md"
        if not changelog_path.exists():
            raise FileNotFoundError(f"Missing CHANGELOG.md at {changelog_path}")
        changelog_text = changelog_path.read_text(encoding="utf-8")
        section_header = f"## [{version}]"
        notes_drafted = False
        if section_header not in changelog_text:
            if not self.config.draft_notes:
                raise ValueError(
                    f"CHANGELOG.md is missing '{section_header}' and draft_notes=False."
                )
            log_res = self._run_cmd(
                ["git", "log", "-n", "15", "--pretty=format:- %s (%h)"],
                cwd=root,
            )
            commits = log_res.stdout.strip() or "- Release maintenance updates."
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            draft_block = (
                f"\n{section_header} - {today}\n\n"
                f"### Changed\n{commits}\n"
            )
            if "## [Unreleased]" in changelog_text:
                changelog_text = changelog_text.replace(
                    "## [Unreleased]",
                    f"## [Unreleased]{draft_block}",
                    1,
                )
            else:
                changelog_text = changelog_text.rstrip() + "\n" + draft_block
            _atomic_write_text(changelog_path, changelog_text)
            notes_drafted = True

        if not self.config.dry_run:
            stage_res = self._run_cmd(
                ["git", "add", "pyproject.toml", "plugin.json", "CHANGELOG.md"],
                cwd=root,
            )
            if stage_res.returncode != 0:
                raise RuntimeError(
                    f"Failed to stage version bump files: {stage_res.stderr.strip()}"
                )
            diff_res = self._run_cmd(["git", "diff", "--cached", "--quiet"], cwd=root)
            if diff_res.returncode != 0:
                commit_res = self._run_cmd(
                    ["git", "commit", "-m", f"chore(release): bump version to {version}"],
                    cwd=root,
                )
                if commit_res.returncode != 0:
                    raise RuntimeError(
                        f"Failed to commit version bump: {commit_res.stderr.strip() or commit_res.stdout.strip()}"
                    )
            rev_res = self._run_cmd(["git", "rev-parse", "HEAD"], cwd=root)
            if rev_res.returncode == 0 and rev_res.stdout.strip():
                self.commit_sha = rev_res.stdout.strip()

        self.state = ReleaseState.VERSION_BUMP
        self._record_event(
            "sync_versions",
            f"Synced pyproject.toml and plugin.json to {version}",
            notes_drafted=notes_drafted,
            commit_sha=self.commit_sha,
        )
        return {"version": version, "notes_drafted": notes_drafted}

    def build_and_attest(self) -> dict[str, Any]:
        """Build wheel + sdist, write SHA256SUMS.txt, and emit SLSA v1.0-style provenance."""
        version = validate_semver(self.config.version)
        root = self._active_root()
        if not self.commit_sha:
            rev_res = self._run_cmd(["git", "rev-parse", "HEAD"], cwd=root)
            if rev_res.returncode != 0 or not rev_res.stdout.strip():
                raise RuntimeError(
                    f"Failed to resolve git rev-parse HEAD for provenance: {rev_res.stderr.strip()}"
                )
            self.commit_sha = rev_res.stdout.strip()
        self.dist_dir.mkdir(parents=True, exist_ok=True)

        build_res = self._run_cmd(
            [
                sys.executable,
                "-m",
                "build",
                "--no-isolation",
                "--sdist",
                "--wheel",
                "--outdir",
                str(self.dist_dir),
            ],
            cwd=root,
            timeout=300.0,
        )
        if build_res.returncode != 0:
            raise RuntimeError(
                f"Package build failed: {build_res.stderr.strip() or build_res.stdout.strip()}"
            )

        artifact_paths = sorted(
            [
                p
                for p in self.dist_dir.iterdir()
                if p.is_file()
                and (
                    (p.name.startswith(f"fractalpus-{version}-") and p.suffix == ".whl")
                    or p.name == f"fractalpus-{version}.tar.gz"
                )
            ],
            key=lambda p: p.name,
        )
        if not artifact_paths:
            raise RuntimeError(f"No wheel or sdist artifacts produced in {self.dist_dir}")

        wheels = [p for p in artifact_paths if p.suffix == ".whl"]
        if not wheels:
            raise RuntimeError(f"No wheel artifact produced for {version} in {self.dist_dir}")
        for wheel_path in wheels:
            _verify_wheel_zero_runtime_deps(wheel_path)

        self.artifacts = [str(p) for p in artifact_paths]
        digests: dict[str, str] = {}
        sha_lines: list[str] = []
        for path in artifact_paths:
            digest = _sha256_file(path)
            digests[path.name] = digest
            sha_lines.append(f"{digest}  {path.name}")

        sha_file = self.dist_dir / "SHA256SUMS.txt"
        _atomic_write_text(sha_file, "\n".join(sha_lines) + "\n")
        self.sha256sums_path = str(sha_file)

        borax_script = root / "scripts" / "borax_stub_audit.py"
        if borax_script.exists():
            borax_res = self._run_cmd(
                [
                    sys.executable,
                    "-I",
                    str(borax_script),
                    "--strict",
                    "--fail-on-p0",
                    "--json",
                ],
                cwd=root,
            )
            if borax_res.returncode != 0:
                raise RuntimeError(
                    f"Borax audit gate failed: {borax_res.stderr.strip() or borax_res.stdout.strip()}"
                )
            borax_receipt: dict[str, Any] = {
                "ran": True,
                "returncode": borax_res.returncode,
                "summary": _tail(borax_res.stdout, 5),
            }
        else:
            borax_receipt = {"ran": False, "reason": "scripts/borax_stub_audit.py not present"}

        fence_checks = {
            "README.md": _check_markdown_fences(root / "README.md"),
            "CHANGELOG.md": _check_markdown_fences(root / "CHANGELOG.md"),
        }
        for name, info in fence_checks.items():
            if info["exists"] and not info["balanced"]:
                raise RuntimeError(f"Unbalanced Markdown code fences in {name}")

        provenance = {
            "_type": "https://in-toto.io/Statement/v1",
            "predicateType": "https://slsa.dev/provenance/v1",
            "subject": [
                {"name": name, "digest": {"sha256": digest}}
                for name, digest in digests.items()
            ],
            "predicate": {
                "buildDefinition": {
                    "buildType": "https://fractalpus.dev/release-train/v1",
                    "externalParameters": {
                        "version": version,
                        "tag": self.tag,
                        "base_ref": self.config.base_ref,
                        "commit_sha": self.commit_sha,
                    },
                },
                "runDetails": {
                    "builder": {"id": f"python-{sys.version.split()[0]}"},
                    "metadata": {
                        "invocationId": f"{self.tag}-{int(time.time())}",
                        "startedOn": _utc_now_iso(),
                    },
                },
                "receipts": {
                    "zero_runtime_dependencies": True,
                    "canary_passed": False,
                    "borax": borax_receipt,
                    "markdown_fences": fence_checks,
                },
            },
        }
        prov_file = self.dist_dir / f"fractalpus-{version}-provenance.json"
        _atomic_write_text(prov_file, json.dumps(provenance, indent=2) + "\n")
        self.provenance_path = str(prov_file)

        self.state = ReleaseState.BUILD_AND_ATTEST
        self._record_event(
            "build_and_attest",
            f"Built {len(artifact_paths)} artifacts and wrote provenance",
            sha256sums_path=self.sha256sums_path,
            provenance_path=self.provenance_path,
        )
        return provenance

    def run_cold_canary(self) -> dict[str, Any]:
        """Install built wheel into an isolated temp venv and run smoke checks."""
        if self.config.skip_canary:
            receipt = {"skipped": True, "ok": True, "checks": []}
            self.canary_receipt = receipt
            self.state = ReleaseState.COLD_CANARY
            self._record_event("run_cold_canary", "Skipped cold canary per config")
            return receipt

        wheels = [Path(p) for p in self.artifacts if p.endswith(".whl")]
        if not wheels:
            raise RuntimeError("No wheel artifact available for cold canary")
        wheel_path = wheels[0]

        venv_dir = Path(tempfile.mkdtemp(prefix="fractalpus-canary-venv-"))
        empty_cwd = Path(tempfile.mkdtemp(prefix="fractalpus-canary-cwd-"))
        try:
            venv_res = self._run_cmd(
                [sys.executable, "-m", "venv", str(venv_dir)],
                timeout=180.0,
            )
            if venv_res.returncode != 0:
                raise RuntimeError(f"Failed to create canary venv: {venv_res.stderr.strip()}")

            bin_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
            py_bin = bin_dir / ("python.exe" if os.name == "nt" else "python")
            fp_bin = bin_dir / ("fractalpus.exe" if os.name == "nt" else "fractalpus")

            install_res = self._run_cmd(
                [str(py_bin), "-m", "pip", "install", "--no-deps", str(wheel_path)],
                timeout=180.0,
            )
            if install_res.returncode != 0:
                raise RuntimeError(
                    f"Canary wheel install failed: {install_res.stderr.strip()}"
                )

            canary_home = empty_cwd / "canary_home"
            canary_home.mkdir(parents=True, exist_ok=True)
            canary_env = os.environ.copy()
            canary_env["HOME"] = str(canary_home)
            canary_env["USERPROFILE"] = str(canary_home)
            canary_env["APPDATA"] = str(canary_home / "AppData" / "Roaming")
            canary_env["LOCALAPPDATA"] = str(canary_home / "AppData" / "Local")
            canary_env["FRACTALPUS_REGISTRY_PATH"] = str(canary_home / "registry.json")

            smoke_commands = [
                [str(fp_bin), "--version"],
                [str(fp_bin), "init", "--auto"],
                [str(fp_bin), "doctor", "--json"],
                [str(fp_bin), "upgrade", "--dry-run", "--json"],
            ]
            checks: list[dict[str, Any]] = []
            for cmd in smoke_commands:
                t0 = time.perf_counter()
                res = self._run_cmd(cmd, cwd=empty_cwd, env=canary_env)
                elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
                checks.append(
                    {
                        "cmd": cmd,
                        "returncode": res.returncode,
                        "duration_ms": elapsed,
                        "stdout_tail": _tail(res.stdout),
                        "stderr_tail": _tail(res.stderr),
                    }
                )
                if res.returncode != 0:
                    raise RuntimeError(
                        f"Canary check failed ({' '.join(cmd)}): {res.stderr.strip() or res.stdout.strip()}"
                    )
                if (
                    self.runner is _default_runner
                    and cmd[1:] == ["--version"]
                    and self.config.version not in res.stdout
                ):
                    raise RuntimeError(
                        f"Canary --version mismatch: expected '{self.config.version}' in {res.stdout.strip()!r}"
                    )

            prov_file = (
                Path(self.provenance_path)
                if self.provenance_path
                else (self.dist_dir / f"fractalpus-{self.config.version}-provenance.json")
            )
            if prov_file.exists():
                prov_data = json.loads(prov_file.read_text(encoding="utf-8"))
                prov_data.setdefault("predicate", {}).setdefault("receipts", {})[
                    "canary_passed"
                ] = True
                _atomic_write_text(prov_file, json.dumps(prov_data, indent=2) + "\n")

            receipt = {
                "skipped": False,
                "ok": True,
                "wheel": str(wheel_path),
                "checks": checks,
            }
            self.canary_receipt = receipt
            self.state = ReleaseState.COLD_CANARY
            self._record_event("run_cold_canary", f"Passed {len(checks)} cold canary checks")
            return receipt
        finally:
            shutil.rmtree(venv_dir, ignore_errors=True)
            shutil.rmtree(empty_cwd, ignore_errors=True)

    def _verify_publish_gates(self) -> None:
        """Fail-closed verification of SHA256SUMS.txt, provenance, and canary gate."""
        version = validate_semver(self.config.version)
        sha_file = self.dist_dir / "SHA256SUMS.txt"
        if not sha_file.exists():
            raise RuntimeError(f"Missing SHA256SUMS.txt at {sha_file}")
        prov_file = self.dist_dir / f"fractalpus-{version}-provenance.json"
        if not prov_file.exists():
            raise RuntimeError(f"Missing provenance file at {prov_file}")

        lines = [
            line.strip()
            for line in sha_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if not lines:
            raise RuntimeError(f"SHA256SUMS.txt is empty at {sha_file}")
        for line in lines:
            parts = line.split(None, 1)
            if len(parts) != 2:
                raise RuntimeError(f"Malformed SHA256SUMS.txt entry: {line!r}")
            expected_digest, filename = parts[0], parts[1].strip()
            artifact_path = self.dist_dir / filename
            if not artifact_path.exists():
                raise RuntimeError(f"Missing artifact listed in SHA256SUMS.txt: {artifact_path}")
            actual_digest = _sha256_file(artifact_path)
            if actual_digest != expected_digest:
                raise RuntimeError(
                    f"SHA-256 mismatch for {filename}: expected {expected_digest}, got {actual_digest}"
                )

        prov_data = json.loads(prov_file.read_text(encoding="utf-8"))
        receipts = prov_data.get("predicate", {}).get("receipts", {})
        if not self.config.skip_canary and receipts.get("canary_passed") is not True:
            raise RuntimeError(
                "Cold canary gate not passed (canary_passed != True in provenance)"
            )

    def publish_tag(self) -> dict[str, Any]:
        """Create annotated tag and push release branch + tag (or record dry-run receipt)."""
        if self.config.dry_run:
            self.state = ReleaseState.TAG_AND_PUBLISH
            self._record_event(
                "publish_tag",
                f"Dry-run: skipped tag creation and push for {self.tag}",
            )
            return {"dry_run": True, "tag": self.tag, "pushed": False}

        self._verify_publish_gates()

        root = self._active_root()
        tag_res = self._run_cmd(
            ["git", "tag", "-a", self.tag, "-m", f"Release {self.tag}"],
            cwd=root,
        )
        if tag_res.returncode != 0:
            raise RuntimeError(f"Failed to create tag {self.tag}: {tag_res.stderr.strip()}")
        self._created_tag = True

        push_res = self._run_cmd(
            [
                "git",
                "push",
                "--atomic",
                "origin",
                self.release_branch,
                f"refs/tags/{self.tag}",
            ],
            cwd=root,
        )
        if push_res.returncode != 0:
            raise RuntimeError(
                f"Failed to push {self.release_branch} and {self.tag}: {push_res.stderr.strip()}"
            )

        self.state = ReleaseState.TAG_AND_PUBLISH
        self._record_event(
            "publish_tag",
            f"Created and pushed {self.tag} and {self.release_branch}",
        )
        return {"dry_run": False, "tag": self.tag, "pushed": True}

    def _rollback_refs(self) -> None:
        """Delete local branch/tag created during this run."""
        if self._created_tag:
            self._run_cmd(["git", "tag", "-d", self.tag], cwd=self.repo_root)
            self._created_tag = False
        if self._created_branch:
            self._run_cmd(
                ["git", "branch", "-D", self.release_branch],
                cwd=self.repo_root,
            )
            self._created_branch = False

    def _write_rollback_receipt(self, error: str) -> str:
        target_dir = self.dist_dir if self.dist_dir.exists() else self.repo_root
        target_dir.mkdir(parents=True, exist_ok=True)
        receipt_path = target_dir / "release_rollback_receipt.json"
        payload = {
            "timestamp": _utc_now_iso(),
            "failed_state": self.state.value,
            "version": self.config.version,
            "tag": self.tag,
            "release_branch": self.release_branch,
            "commit_sha": self.commit_sha,
            "error": error,
            "events": self.events,
        }
        _atomic_write_text(receipt_path, json.dumps(payload, indent=2) + "\n")
        return str(receipt_path)

    def run(self) -> ReleaseTrainResult:
        """Execute the full release train FSM with fail-closed rollback."""
        phases = [
            ("cut_branch", self.cut_branch),
            ("sync_versions", self.sync_versions),
            ("build_and_attest", self.build_and_attest),
            ("run_cold_canary", self.run_cold_canary),
            ("publish_tag", self.publish_tag),
        ]
        try:
            for name, fn in phases:
                t0 = time.perf_counter()
                fn()
                self.timings_ms[name] = round((time.perf_counter() - t0) * 1000.0, 2)
            self.state = ReleaseState.DONE
            self._record_event("run", "Release train completed successfully")
            return ReleaseTrainResult(
                ok=True,
                state=self.state.value,
                version=self.config.version,
                tag=self.tag,
                release_branch=self.release_branch,
                commit_sha=self.commit_sha,
                artifacts=self.artifacts,
                sha256sums_path=self.sha256sums_path,
                provenance_path=self.provenance_path,
                rollback_receipt_path=None,
                canary_receipt=self.canary_receipt,
                timings_ms=self.timings_ms,
                events=self.events,
                error=None,
            )
        except Exception as exc:
            err_msg = str(exc)
            self._cleanup_worktree()
            self._rollback_refs()
            self._record_event("rollback", f"Rolling back due to error: {err_msg}")
            self.rollback_receipt_path = self._write_rollback_receipt(err_msg)
            self.state = ReleaseState.ROLLED_BACK
            return ReleaseTrainResult(
                ok=False,
                state=self.state.value,
                version=self.config.version,
                tag=self.tag,
                release_branch=self.release_branch,
                commit_sha=self.commit_sha,
                artifacts=self.artifacts,
                sha256sums_path=self.sha256sums_path,
                provenance_path=self.provenance_path,
                rollback_receipt_path=self.rollback_receipt_path,
                canary_receipt=self.canary_receipt,
                timings_ms=self.timings_ms,
                events=self.events,
                error=err_msg,
            )
        finally:
            self._cleanup_worktree()

    def dry_run_plan(self) -> dict[str, Any]:
        """Return a deterministic, non-mutating release train merge-order and gate plan."""
        validate_semver(self.config.version)
        return {
            "schema_version": "1.0",
            "version": self.config.version,
            "tag": self.tag,
            "release_branch": self.release_branch,
            "base_ref": self.config.base_ref,
            "dry_run": True,
            "mutates_state": False,
            "order": [
                "cut_branch",
                "sync_versions",
                "build_and_attest",
                "run_cold_canary",
                "publish_tag",
            ],
            "gates": [
                {
                    "phase": "cut_branch",
                    "state": ReleaseState.BRANCH_CUT.value,
                    "enabled": True,
                    "mutates_git": not self.config.dry_run,
                },
                {
                    "phase": "sync_versions",
                    "state": ReleaseState.VERSION_BUMP.value,
                    "enabled": True,
                    "draft_notes": self.config.draft_notes,
                    "mutates_git": not self.config.dry_run,
                },
                {
                    "phase": "build_and_attest",
                    "state": ReleaseState.BUILD_AND_ATTEST.value,
                    "enabled": True,
                    "mutates_git": False,
                },
                {
                    "phase": "run_cold_canary",
                    "state": ReleaseState.COLD_CANARY.value,
                    "enabled": not self.config.skip_canary,
                    "mutates_git": False,
                },
                {
                    "phase": "publish_tag",
                    "state": ReleaseState.TAG_AND_PUBLISH.value,
                    "enabled": not self.config.dry_run,
                    "mutates_git": not self.config.dry_run,
                },
            ],
        }

    def export_stage_telemetry(self) -> dict[str, Any]:
        """Return a defensive read-only snapshot of current stage telemetry."""
        return {
            "state": (
                self.state.value
                if isinstance(self.state, ReleaseState)
                else str(self.state)
            ),
            "version": self.config.version,
            "tag": self.tag,
            "commit_sha": self.commit_sha,
            "timings_ms": copy.deepcopy(self.timings_ms),
            "events": copy.deepcopy(self.events),
            "canary_receipt": copy.deepcopy(self.canary_receipt),
            "artifacts": copy.deepcopy(self.artifacts),
            "sha256sums_path": self.sha256sums_path,
            "provenance_path": self.provenance_path,
        }


def export_stage_telemetry(
    target: ReleaseTrainController | ReleaseTrainResult,
) -> dict[str, Any]:
    """Export a defensive copy of stage telemetry from a controller or result."""
    if isinstance(target, ReleaseTrainController):
        return target.export_stage_telemetry()
    if isinstance(target, ReleaseTrainResult):
        return {
            "state": (
                target.state.value
                if isinstance(target.state, ReleaseState)
                else str(target.state)
            ),
            "version": target.version,
            "tag": target.tag,
            "commit_sha": target.commit_sha,
            "timings_ms": copy.deepcopy(target.timings_ms),
            "events": copy.deepcopy(target.events),
            "canary_receipt": copy.deepcopy(target.canary_receipt),
            "artifacts": copy.deepcopy(target.artifacts),
            "sha256sums_path": target.sha256sums_path,
            "provenance_path": target.provenance_path,
        }
    raise TypeError(
        f"Expected ReleaseTrainController or ReleaseTrainResult, got {type(target).__name__}"
    )


def build_dry_run_plan(config: ReleaseTrainConfig) -> dict[str, Any]:
    """Build a deterministic, non-mutating release train plan for the given config."""
    return ReleaseTrainController(config).dry_run_plan()


def build_parser() -> argparse.ArgumentParser:
    """Build the standalone CLI parser for release train dry-run planning."""
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.release_train",
        description="Emit a deterministic, non-mutating release train merge-order and gate plan.",
    )
    parser.add_argument(
        "--version",
        required=True,
        help="Target strict semver release version (e.g. 1.12.0).",
    )
    parser.add_argument(
        "--base-ref",
        default="origin/main",
        help="Base git ref for the release branch (default: origin/main).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Emit a deterministic non-mutating plan without modifying git or GitHub state.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Output a compact single-line JSON plan summary.",
    )
    parser.add_argument(
        "--draft-notes",
        action="store_true",
        default=False,
        help="Include draft changelog note generation in the sync_versions gate plan.",
    )
    parser.add_argument(
        "--skip-canary",
        action="store_true",
        default=False,
        help="Mark the run_cold_canary gate as disabled in the plan.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint emitting a deterministic non-mutating release train plan."""
    args = build_parser().parse_args(argv)
    cfg = ReleaseTrainConfig(
        version=args.version,
        base_ref=args.base_ref,
        dry_run=True,
        draft_notes=args.draft_notes,
        skip_canary=args.skip_canary,
        json_output=args.json,
    )
    try:
        plan = build_dry_run_plan(cfg)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(plan, separators=(",", ":"), sort_keys=True))
    else:
        print(f"Release plan for {plan['version']} ({plan['tag']})")
        print(f"Branch: {plan['release_branch']} from {plan['base_ref']}")
        print(f"Mutates state: {plan['mutates_state']}")
        print("Order: " + " -> ".join(plan["order"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
