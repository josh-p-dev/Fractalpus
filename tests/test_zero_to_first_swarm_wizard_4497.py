"""Clean-room E2E and unit tests for the Zero-to-First-Swarm wizard & Living Architecture Map."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from fractalpus.onboarding.living_arch_map import (
    DEFAULT_ARCH_MAP_REL,
    render_living_architecture_md,
    scan_repo_architecture,
)
from fractalpus.onboarding.starter_config import (
    build_starter_config,
    sanitize_github_repo_slug,
)
from fractalpus.onboarding.zero_to_swarm_wizard import (
    QuickstartResult,
    detect_github_repo,
    format_quickstart_summary,
    run_zero_to_swarm_wizard,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SENTINEL_SECRET = "dummy-sentinel-never-echo-4497"


def _cli_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build subprocess environment with worktree root on PYTHONPATH."""
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    root_str = str(REPO_ROOT)
    if existing_pp:
        env["PYTHONPATH"] = f"{root_str}{os.pathsep}{existing_pp}"
    else:
        env["PYTHONPATH"] = root_str
    if extra:
        env.update(extra)
    return env


def _run_cli(
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: float = 60.0,
) -> subprocess.CompletedProcess[str]:
    """Invoke ``python -m fractalpus.cli <args>`` and return the completed process."""
    return subprocess.run(
        [sys.executable, "-m", "fractalpus.cli", *args],
        cwd=str(REPO_ROOT),
        env=_cli_env(env),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _git_init_and_commit(repo_dir: Path, *, remote_url: str | None = None) -> None:
    """Initialize a real git repository in ``repo_dir`` and commit all files."""
    subprocess.run(
        ["git", "init"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "cleanroom-test@example.com"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Cleanroom Tester"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    )
    if remote_url:
        subprocess.run(
            ["git", "remote", "add", "origin", remote_url],
            cwd=str(repo_dir),
            check=True,
            capture_output=True,
            text=True,
        )
    subprocess.run(
        ["git", "add", "."],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "initial cleanroom fixture"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    )


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


@pytest.fixture
def cleanroom_repo(tmp_path: Path) -> Path:
    """Create a real clean-room git repo outside the Fractalpus repo."""
    repo = tmp_path / "sample_app"
    repo.mkdir(parents=True)

    # Python package with internal imports, class, function, and entrypoint.
    _write_text(repo / "src_pkg" / "__init__.py", '"""Sample package."""\n')
    _write_text(
        repo / "src_pkg" / "helpers.py",
        (
            "def normalize_label(value: str) -> str:\n"
            '    """Normalize a label string."""\n'
            "    return value.strip().lower()\n"
        ),
    )
    _write_text(
        repo / "src_pkg" / "core.py",
        (
            "from .helpers import normalize_label\n\n\n"
            "class SampleEngine:\n"
            '    """Core sample engine class."""\n\n'
            "    def run(self, name: str) -> str:\n"
            "        return normalize_label(name)\n\n\n"
            "def build_greeting(target: str) -> str:\n"
            '    """Build a greeting using SampleEngine."""\n'
            "    return f'hello {SampleEngine().run(target)}'\n"
        ),
    )
    _write_text(
        repo / "src_pkg" / "app.py",
        (
            "from .core import build_greeting\n\n\n"
            "def main() -> int:\n"
            "    print(build_greeting('World'))\n"
            "    return 0\n\n\n"
            'if __name__ == "__main__":\n'
            "    raise SystemExit(main())\n"
        ),
    )
    _write_text(
        repo / "tests" / "test_core.py",
        (
            "from src_pkg.core import build_greeting\n\n\n"
            "def test_build_greeting() -> None:\n"
            "    assert build_greeting(' World ') == 'hello world'\n"
        ),
    )

    # JavaScript package with internal import.
    _write_text(
        repo / "package.json",
        json.dumps(
            {
                "name": "sample-web",
                "version": "0.1.0",
                "main": "web/index.js",
            },
            indent=2,
        )
        + "\n",
    )
    _write_text(
        repo / "web" / "util.js",
        "export function formatTitle(s) { return String(s).trim(); }\n",
    )
    _write_text(
        repo / "web" / "index.js",
        (
            "import { formatTitle } from './util.js';\n"
            "export function render() { return formatTitle('App'); }\n"
        ),
    )

    # GitHub Actions CI workflow.
    _write_text(
        repo / ".github" / "workflows" / "ci.yml",
        (
            "name: CI\n"
            "on: [push]\n"
            "jobs:\n"
            "  test:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - uses: actions/checkout@v4\n"
        ),
    )

    _git_init_and_commit(repo, remote_url="https://github.com/acme/sample-app.git")
    return repo


def _assert_sentinel_absent(sentinel: str, paths: list[Path], *texts: str) -> None:
    """Assert that a secret sentinel never appears in CLI output or written files."""
    for text in texts:
        assert sentinel not in text, "Secret sentinel leaked into CLI output"
    for base in paths:
        if not base.exists():
            continue
        files = [base] if base.is_file() else [p for p in base.rglob("*") if p.is_file()]
        for file_path in files:
            if ".git" in file_path.parts:
                continue
            data = file_path.read_bytes().decode("utf-8", errors="ignore")
            assert sentinel not in data, f"Secret sentinel leaked into {file_path}"


def test_quickstart_cli_non_interactive_cleanroom(cleanroom_repo: Path, tmp_path: Path) -> None:
    """Run ``quickstart --non-interactive`` live via subprocess and verify all outputs."""
    user_cfg = tmp_path / "user_config" / "config.json"

    start = time.monotonic()
    proc = _run_cli(
        [
            "quickstart",
            "--non-interactive",
            "--profile",
            "balanced",
            "--repo-root",
            str(cleanroom_repo),
            "--user-config",
            str(user_cfg),
            "--json",
        ],
        env={"OPENROUTER_API_KEY": SENTINEL_SECRET},
    )
    elapsed = time.monotonic() - start

    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert elapsed < 60.0

    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["profile"] == "balanced"
    assert payload["non_interactive"] is True
    assert payload["api_keys"]["OPENROUTER_API_KEY"]["present"] is True
    assert payload["doctor_ok"] is True

    # Required onboarded files exist and are valid.
    cfg_path = cleanroom_repo / ".ops" / "fractalpus.json"
    ops_gitignore = cleanroom_repo / ".ops" / ".gitignore"
    agents_md = cleanroom_repo / "AGENTS.md"
    arch_md = cleanroom_repo / DEFAULT_ARCH_MAP_REL

    assert cfg_path.is_file()
    cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert isinstance(cfg_data, dict)
    assert isinstance(cfg_data.get("models"), dict) and cfg_data["models"]

    assert ops_gitignore.is_file()
    assert ops_gitignore.read_text(encoding="utf-8").strip()

    assert agents_md.is_file()
    agents_text = agents_md.read_text(encoding="utf-8")
    assert re.search(
        r"<!-- FRACTALPUS:MANAGED:START -->.*?<!-- FRACTALPUS:MANAGED:END -->",
        agents_text,
        flags=re.DOTALL,
    )

    assert arch_md.is_file()
    arch_text = arch_md.read_text(encoding="utf-8")
    arch_snapshot = scan_repo_architecture(cleanroom_repo)
    mods_by_path = {m.path.replace("\\", "/"): m for m in arch_snapshot.modules}
    core_mod = mods_by_path.get("src_pkg/core.py")
    assert core_mod is not None
    expected_symbols = {"SampleEngine", "build_greeting"}
    assert expected_symbols.issubset(set(core_mod.symbols))
    assert all(sym in arch_text for sym in expected_symbols)
    app_mod = mods_by_path.get("src_pkg/app.py")
    assert app_mod is not None and app_mod.is_entrypoint is True
    assert any(Path(wf).name == "ci.yml" for wf in arch_snapshot.ci_workflows)
    assert any(Path(wf).stem in arch_text for wf in arch_snapshot.ci_workflows)
    mermaid_match = re.search(r"```mermaid\s*\n(.*?)\n```", arch_text, flags=re.DOTALL)
    assert mermaid_match is not None, "Expected fenced Mermaid block in LIVING_ARCHITECTURE.md"
    mermaid_lines = [line.strip() for line in mermaid_match.group(1).splitlines() if line.strip()]
    assert mermaid_lines, "Mermaid block must not be empty"
    header_tokens = mermaid_lines[0].split()
    assert len(header_tokens) == 2 and header_tokens[0] == "flowchart" and header_tokens[1] == "TD"
    assert any(re.match(r'[A-Za-z0-9_]+\["[^"]+"\]', line) for line in mermaid_lines[1:]), (
        "Expected quoted Mermaid node labels in LIVING_ARCHITECTURE.md"
    )
    assert re.search(r"<!-- arch-fingerprint: [0-9a-f]{64} -->", arch_text)

    # Zero secret leakage in stdout, stderr, repo files, or user config.
    _assert_sentinel_absent(
        SENTINEL_SECRET,
        [cleanroom_repo, user_cfg.parent],
        proc.stdout,
        proc.stderr,
    )


def test_arch_map_cli_drift_detection(cleanroom_repo: Path, tmp_path: Path) -> None:
    """Verify ``arch-map --write`` and ``--check`` detect module additions and deletions."""
    user_cfg = tmp_path / "user_cfg.json"
    init_proc = _run_cli(
        [
            "quickstart",
            "--non-interactive",
            "--profile",
            "balanced",
            "--repo-root",
            str(cleanroom_repo),
            "--user-config",
            str(user_cfg),
            "--skip-doctor",
            "--json",
        ]
    )
    assert init_proc.returncode == 0, init_proc.stderr

    # Clean state -> exit 0.
    check_clean = _run_cli(["arch-map", "--repo-root", str(cleanroom_repo), "--check"])
    assert check_clean.returncode == 0, check_clean.stdout + check_clean.stderr

    # Add a new Python module -> drift detected (exit 1).
    _write_text(
        cleanroom_repo / "src_pkg" / "new_module.py",
        "def added_feature() -> int:\n    return 42\n",
    )
    check_stale = _run_cli(["arch-map", "--repo-root", str(cleanroom_repo), "--check"])
    assert check_stale.returncode == 1

    # Re-generate -> exit 0 and contains new_module.
    write_proc = _run_cli(["arch-map", "--repo-root", str(cleanroom_repo), "--write"])
    assert write_proc.returncode == 0, write_proc.stdout + write_proc.stderr
    arch_md = cleanroom_repo / DEFAULT_ARCH_MAP_REL
    arch_text = arch_md.read_text(encoding="utf-8")
    assert "new_module" in arch_text

    # Up to date again -> exit 0.
    check_updated = _run_cli(["arch-map", "--repo-root", str(cleanroom_repo), "--check"])
    assert check_updated.returncode == 0

    # Delete map -> check fails (exit 1).
    arch_md.unlink()
    check_missing = _run_cli(["arch-map", "--repo-root", str(cleanroom_repo), "--check"])
    assert check_missing.returncode == 1


def test_multilanguage_scan_and_fingerprint_determinism(tmp_path: Path) -> None:
    """Rust, Go, and Blood files are detected and yield deterministic SHA-256 fingerprints."""
    repo = tmp_path / "polyglot_repo"
    repo.mkdir()

    # Rust
    _write_text(repo / "Cargo.toml", '[package]\nname = "demo"\nversion = "0.1.0"\n')
    _write_text(repo / "src" / "main.rs", "fn main() {}\n")
    # Go
    _write_text(repo / "go.mod", "module example.com/demo\n\ngo 1.22\n")
    _write_text(repo / "main.go", "package main\n\nfunc main() {}\n")
    # Blood
    _write_text(repo / "package.blood", 'package "demo"\n')
    _write_text(repo / "src" / "main.blood", "fn main() -> i32 { 0 }\n")

    map_a = scan_repo_architecture(repo)
    map_b = scan_repo_architecture(repo)

    assert re.fullmatch(r"[0-9a-f]{64}", map_a.fingerprint)
    assert map_a.fingerprint == map_b.fingerprint
    assert render_living_architecture_md(map_a) == render_living_architecture_md(map_b)

    detected_langs = {lang.lower() for lang in map_a.languages}
    assert "rust" in detected_langs
    assert "go" in detected_langs
    assert "blood" in detected_langs

    module_paths = {m.path.replace("\\", "/") for m in map_a.modules}
    assert "src/main.rs" in module_paths
    assert "main.go" in module_paths
    assert "src/main.blood" in module_paths


def test_interactive_wizard_prompts_and_hints(cleanroom_repo: Path, tmp_path: Path) -> None:
    """Interactive mode uses supplied input_fn/output_fn without touching stdin/stdout."""
    user_cfg = tmp_path / "interactive_user_cfg.json"
    answers = iter(["high", "y"])
    prompts_seen: list[str] = []
    outputs: list[str] = []

    def fake_input(prompt: str) -> str:
        prompts_seen.append(prompt)
        return next(answers, "")

    result = run_zero_to_swarm_wizard(
        cleanroom_repo,
        non_interactive=False,
        user_config_path=user_cfg,
        skip_doctor=True,
        input_fn=fake_input,
        output_fn=outputs.append,
        env={},
    )

    assert result.ok is True
    assert result.non_interactive is False
    assert result.profile == "high"
    assert result.github_repo == "acme/sample-app"
    assert result.first_swarm_hint.strip() != ""
    assert len(prompts_seen) >= 2
    combined_output = "\n".join(outputs)
    assert result.first_swarm_hint in combined_output or "swarm" in combined_output.lower()


def test_agents_md_preservation_and_idempotency(cleanroom_repo: Path, tmp_path: Path) -> None:
    """Pre-existing AGENTS.md content is preserved and managed markers are never duplicated."""
    user_cfg = tmp_path / "agents_user_cfg.json"
    custom_section = (
        "# My Custom Project Rules\n\n"
        "- Always run `pytest -q` before merging.\n"
        "- Keep API responses deterministic.\n"
    )
    agents_path = cleanroom_repo / "AGENTS.md"
    _write_text(agents_path, custom_section)

    first = run_zero_to_swarm_wizard(
        cleanroom_repo,
        non_interactive=True,
        profile="balanced",
        user_config_path=user_cfg,
        skip_doctor=True,
        env={},
    )
    assert first.ok is True

    text_after_first = agents_path.read_text(encoding="utf-8")
    assert "# My Custom Project Rules" in text_after_first
    assert "Always run `pytest -q` before merging." in text_after_first
    assert text_after_first.count("<!-- FRACTALPUS:MANAGED:START -->") == 1
    assert text_after_first.count("<!-- FRACTALPUS:MANAGED:END -->") == 1

    # Second run must remain idempotent.
    second = run_zero_to_swarm_wizard(
        cleanroom_repo,
        non_interactive=True,
        profile="balanced",
        user_config_path=user_cfg,
        skip_doctor=True,
        env={},
    )
    assert second.ok is True

    text_after_second = agents_path.read_text(encoding="utf-8")
    assert "# My Custom Project Rules" in text_after_second
    assert text_after_second.count("<!-- FRACTALPUS:MANAGED:START -->") == 1
    assert text_after_second.count("<!-- FRACTALPUS:MANAGED:END -->") == 1


@pytest.mark.parametrize(
    ("remote_url", "expected"),
    [
        ("https://github.com/org/repo.git", "org/repo"),
        ("git@github.com:org/repo.git", "org/repo"),
        ("ssh://git@github.com/org/repo.git", "org/repo"),
    ],
)
def test_detect_github_repo_url_variants(
    tmp_path: Path,
    remote_url: str,
    expected: str,
) -> None:
    """``detect_github_repo`` parses HTTPS, SCP-style SSH, and ssh:// GitHub URLs."""
    repo = tmp_path / "url_repo"
    repo.mkdir()
    _write_text(repo / "README.md", "hello\n")
    _git_init_and_commit(repo, remote_url=remote_url)

    assert detect_github_repo(repo) == expected


def test_detect_github_repo_explicit_override(tmp_path: Path) -> None:
    """Explicit override takes precedence over git origin remote."""
    repo = tmp_path / "override_repo"
    repo.mkdir()
    _write_text(repo / "README.md", "hello\n")
    _git_init_and_commit(repo, remote_url="https://github.com/other/place.git")

    assert detect_github_repo(repo, override="  custom-org/custom-repo.git  ") == (
        "custom-org/custom-repo"
    )


@pytest.mark.parametrize(
    ("remote_url", "expected"),
    [
        ("https://user:FAKE@example.com/acme/project.git", ""),
        ("https://user:FAKE@github.com/acme/project.git", "acme/project"),
        ("https://github.com/acme/project.git?token=FAKE", "acme/project"),
        ("git@github.com:acme/project.git", "acme/project"),
        ("ssh://git@github.com:2222/acme/project.git", "acme/project"),
        ("https://user:FAKE@gitlab.example/acme/project.git", ""),
    ],
)
def test_detect_github_repo_sanitizes_credential_bearing_origins(
    tmp_path: Path,
    remote_url: str,
    expected: str,
) -> None:
    """B3B-16: Credential-bearing and non-GitHub origins are stripped or rejected."""
    repo = tmp_path / "cred_repo"
    repo.mkdir()
    _write_text(repo / "README.md", "hello\n")
    _git_init_and_commit(repo, remote_url=remote_url)

    assert sanitize_github_repo_slug(remote_url) == expected
    assert detect_github_repo(repo) == expected


def test_build_starter_config_and_summary_scrub_credentials() -> None:
    """B3B-16: build_starter_config and format_quickstart_summary never leak credentials."""
    dirty_origin = "https://user:FAKE@example.com/acme/project.git"
    cfg = build_starter_config(github_repo=dirty_origin)
    assert cfg["github"]["repo"] == ""
    assert "FAKE" not in json.dumps(cfg)

    result = QuickstartResult(
        ok=True,
        repo_root="/tmp/repo",
        profile="balanced",
        github_repo=dirty_origin,
        non_interactive=True,
        elapsed_ms=1.0,
        written_files=(),
        api_keys={},
        activated_organs=(),
        arch_map_path="",
        arch_fingerprint="",
        doctor_ok=None,
        doctor_summary="skipped",
        first_swarm_hint="next",
        warnings=(),
    )
    summary = format_quickstart_summary(result)
    assert "FAKE" not in summary
    assert "(not bound)" in summary


def test_quickstart_cli_non_interactive_strips_credential_origin(tmp_path: Path) -> None:
    """B3B-16: Live CLI quickstart never leaks credentials from git origin."""
    repo = tmp_path / "cli_cred_repo"
    repo.mkdir()
    _write_text(repo / "README.md", "hello\n")
    _git_init_and_commit(repo, remote_url="https://user:FAKE@example.com/acme/project.git")
    user_cfg = tmp_path / "user_config" / "config.json"

    proc = _run_cli(
        [
            "quickstart",
            "--non-interactive",
            "--profile",
            "balanced",
            "--repo-root",
            str(repo),
            "--user-config",
            str(user_cfg),
            "--skip-doctor",
            "--json",
        ]
    )

    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["github_repo"] == ""
    _assert_sentinel_absent("FAKE", [repo], proc.stdout, proc.stderr)


def test_quickstart_interactive_strips_credential_origin(tmp_path: Path) -> None:
    """B3B-16: Interactive wizard accepting detected origin never leaks credentials."""
    repo = tmp_path / "interactive_cred_repo"
    repo.mkdir()
    _write_text(repo / "README.md", "hello\n")
    _git_init_and_commit(repo, remote_url="https://user:FAKE@example.com/acme/project.git")
    user_cfg = tmp_path / "interactive_cred_cfg.json"
    answers = iter(["balanced", "y"])
    outputs: list[str] = []

    result = run_zero_to_swarm_wizard(
        repo,
        non_interactive=False,
        user_config_path=user_cfg,
        skip_doctor=True,
        input_fn=lambda _prompt: next(answers, ""),
        output_fn=outputs.append,
        env={},
    )

    assert result.ok is True
    assert result.github_repo == ""
    _assert_sentinel_absent(
        "FAKE",
        [repo / "AGENTS.md", repo / ".ops" / "fractalpus.json"],
        "\n".join(outputs),
    )


@pytest.mark.parametrize("profile", ["balanced", "high"])
def test_quickstart_preserves_existing_repo_opt_outs(tmp_path: Path, profile: str) -> None:
    """B3B-15: Quickstart preserves existing user_opt_outs and custom keys by default."""
    repo = tmp_path / f"opt_out_repo_{profile}"
    repo.mkdir()
    _write_text(repo / "README.md", "hello\n")
    existing_cfg = {
        "schema_version": "1.0",
        "org_name": "ExistingOrg",
        "user_opt_outs": ["native_hooks", "adhoc_interceptor"],
        "native_hooks": {"enabled": False},
        "adhoc_interceptor": {"mode": "off"},
        "custom_keep": {"sentinel": "keep-me"},
    }
    cfg_path = repo / ".ops" / "fractalpus.json"
    _write_text(cfg_path, json.dumps(existing_cfg, indent=2) + "\n")
    _git_init_and_commit(repo)
    user_cfg = tmp_path / f"opt_out_user_{profile}.json"

    result = run_zero_to_swarm_wizard(
        repo,
        non_interactive=True,
        profile=profile,
        user_config_path=user_cfg,
        skip_doctor=True,
        env={},
    )

    assert result.ok is True
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert cfg["user_opt_outs"] == ["native_hooks", "adhoc_interceptor"]
    assert cfg["native_hooks"]["enabled"] is False
    assert cfg["adhoc_interceptor"]["mode"] == "off"
    assert cfg["smartscripts"]["adhoc_interceptor"]["mode"] == "off"
    assert cfg["custom_keep"] == {"sentinel": "keep-me"}


def test_quickstart_scrubs_existing_credential_github_repo(tmp_path: Path) -> None:
    """B3B-15/B3B-16: Re-running quickstart scrubs credential-bearing existing github.repo."""
    repo = tmp_path / "scrub_existing_repo"
    repo.mkdir()
    _write_text(repo / "README.md", "hello\n")
    existing_cfg = {
        "schema_version": "1.0",
        "org_name": "ExistingOrg",
        "github": {
            "repo": "https://user:FAKE@example.com/acme/project.git",
            "enforce_issue_binding": True,
        },
        "custom_keep": {"sentinel": "keep-me"},
    }
    cfg_path = repo / ".ops" / "fractalpus.json"
    _write_text(cfg_path, json.dumps(existing_cfg, indent=2) + "\n")
    _git_init_and_commit(repo)
    user_cfg = tmp_path / "scrub_existing_user.json"

    result = run_zero_to_swarm_wizard(
        repo,
        non_interactive=True,
        profile="balanced",
        user_config_path=user_cfg,
        skip_doctor=True,
        env={},
    )

    assert result.ok is True
    cfg_text = cfg_path.read_text(encoding="utf-8")
    cfg = json.loads(cfg_text)
    assert cfg["github"]["repo"] == ""
    assert "FAKE" not in cfg_text
    assert cfg["custom_keep"] == {"sentinel": "keep-me"}


def test_quickstart_reset_config_discards_existing_opt_outs(tmp_path: Path) -> None:
    """B3B-15: reset_config=True replaces existing config instead of merging it."""
    repo = tmp_path / "reset_opt_out_repo"
    repo.mkdir()
    _write_text(repo / "README.md", "hello\n")
    existing_cfg = {
        "schema_version": "1.0",
        "org_name": "ExistingOrg",
        "user_opt_outs": ["native_hooks", "adhoc_interceptor"],
        "native_hooks": {"enabled": False},
        "adhoc_interceptor": {"mode": "off"},
        "custom_keep": {"sentinel": "keep-me"},
    }
    cfg_path = repo / ".ops" / "fractalpus.json"
    _write_text(cfg_path, json.dumps(existing_cfg, indent=2) + "\n")
    _git_init_and_commit(repo)
    user_cfg = tmp_path / "reset_opt_out_user.json"

    result = run_zero_to_swarm_wizard(
        repo,
        non_interactive=True,
        profile="balanced",
        user_config_path=user_cfg,
        skip_doctor=True,
        reset_config=True,
        env={},
    )

    assert result.ok is True
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "custom_keep" not in cfg
    assert cfg.get("user_opt_outs") != ["native_hooks", "adhoc_interceptor"]
