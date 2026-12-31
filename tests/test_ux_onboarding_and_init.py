"""Real behavioral tests for UX-2 (#5575): frictionless org setup & repo-aware onboarding."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from fractalpus.skill_prefs.emergent_interview import (
    build_parameterized_execution_spec,
    generate_emergent_interview,
    inspect_project_context,
    render_ask_question_payload,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )


def _clean_env_without_keys() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("OPENROUTER_API_KEY", None)
    env.pop("JEV_API_KEY", None)
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["FRACTALPUS_SKIP_NATIVE_AUTO_INSTALL"] = "1"
    return env


def test_greenfield_zero_commit_init_clean_git_status_and_keys_grace(tmp_path: Path) -> None:
    """Real 0-commit git init repo with no remote and no API keys initializes cleanly."""
    repo = tmp_path / "greenfield_repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")

    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cli", "init", str(repo), "--yes", "--no-smartscripts"],
        cwd=str(REPO_ROOT),
        env=_clean_env_without_keys(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"

    exclude_path = repo / ".git" / "info" / "exclude"
    assert exclude_path.is_file()
    exclude_text = exclude_path.read_text(encoding="utf-8")
    assert ".ops/" in exclude_text
    assert "worktrees/" in exclude_text

    status_out = _git(repo, "status", "--porcelain").stdout
    untracked_lines = [ln.strip() for ln in status_out.splitlines() if ln.strip()]
    assert not any(".ops" in ln for ln in untracked_lines), f"Unexpected .ops/ noise: {untracked_lines}"
    assert not any("worktrees" in ln for ln in untracked_lines), f"Unexpected worktrees/ noise: {untracked_lines}"

    combined = proc.stdout + "\n" + proc.stderr
    assert "Fractalpus initialized in" in combined
    assert "$0" in combined or "/setup-keys" in combined or "setup-keys" in combined


def test_emergent_interview_adapts_greenfield_vs_brownfield_and_no_interactive_flag(
    tmp_path: Path, monkeypatch
) -> None:
    """Onboarding interviews genuinely adapt to greenfield vs brownfield repos and never emit --interactive."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_API_KEY", raising=False)

    # 1. Greenfield 0-commit repo
    green = tmp_path / "empty_app"
    green.mkdir(parents=True, exist_ok=True)
    _git(green, "init")

    green_ctx = inspect_project_context(green)
    assert green_ctx.is_greenfield is True
    assert green_ctx.has_remote is False
    assert green_ctx.has_ops_config is False
    assert green_ctx.openrouter_key_configured is False
    assert green_ctx.jev_key_configured is False

    for skill in ("init-org", "fractalpus"):
        plan = generate_emergent_interview(skill, green_ctx)
        assert len(plan.rounds) == 1
        assert len(plan.rounds[0].questions) == 3
        payload = render_ask_question_payload(plan.rounds[0])
        assert len(payload) == 3
        combined_text = " ".join(q.question + " " + q.rationale + " " + " ".join(q.options) for q in plan.rounds[0].questions)
        assert "0 commits" in combined_text.lower() or "greenfield" in combined_text.lower() or "brand-new" in combined_text.lower()
        assert "$0" in combined_text or "setup-keys" in combined_text

        spec = build_parameterized_execution_spec(
            skill,
            green_ctx,
            {"autonomy_profile": "balanced", "setup_mode": "scaffold", "optional_features": ["ghost_hands"]},
        )
        assert spec["autonomy_profile"] == "balanced"
        assert "--interactive" not in spec["init_command"]
        assert "--yes" in spec["init_command"]
        assert "--autonomy balanced" in spec["init_command"]

    # 2. Brownfield repo with commits + Python & Node/TypeScript files
    brown = tmp_path / "brownfield_app"
    brown.mkdir(parents=True, exist_ok=True)
    (brown / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
    (brown / "package.json").write_text('{"name": "demo", "version": "0.1.0"}\n', encoding="utf-8")
    _git(brown, "init")
    _git(brown, "config", "user.name", "Test User")
    _git(brown, "config", "user.email", "test@example.invalid")
    _git(brown, "add", ".")
    _git(brown, "commit", "-m", "initial commit")

    brown_ctx = inspect_project_context(brown)
    assert brown_ctx.is_greenfield is False
    assert brown_ctx.recent_commit_count >= 1
    assert "Python" in brown_ctx.languages
    assert "Node/TypeScript" in brown_ctx.languages

    brown_plan = generate_emergent_interview("init-org", brown_ctx)
    brown_text = " ".join(
        q.question + " " + q.rationale + " " + " ".join(q.options)
        for q in brown_plan.rounds[0].questions
    )
    assert "Python" in brown_text
    assert "Node/TypeScript" in brown_text


def test_non_tty_interactive_flag_falls_back_cleanly_without_hanging(tmp_path: Path) -> None:
    """Real subprocess with stdin=DEVNULL and --interactive exits 0 with actionable guidance."""
    repo = tmp_path / "nontty_repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")

    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cli", "init", str(repo), "--interactive", "--no-smartscripts"],
        cwd=str(REPO_ROOT),
        env=_clean_env_without_keys(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert "--autonomy" in proc.stdout
    assert "--yes" in proc.stdout
    assert "Fractalpus initialized in" in proc.stdout


def test_onboarding_skills_have_no_interactive_traps_and_pass_syntax_gate() -> None:
    """Skills files contain zero --interactive TTY traps and pass slash_command_syntax_gate.py."""
    for rel in ("skills/fractalpus/SKILL.md", "skills/init-org/SKILL.md"):
        content = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "fractalpus init --interactive" not in content
        assert "polyglot_onboard --repo . --interactive" not in content

    gate_proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(REPO_ROOT / "scripts" / "slash_command_syntax_gate.py"),
            "--paths",
            "skills/fractalpus/SKILL.md",
            "skills/init-org/SKILL.md",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )
    assert gate_proc.returncode == 0, f"stdout:\n{gate_proc.stdout}\nstderr:\n{gate_proc.stderr}"


def test_polyglot_workspace_detection_ops_harvesting_and_grounded_skills(tmp_path: Path) -> None:
    """inspect_project_context detects polyglot workspace langs, .ops/ scars/handoffs, and hot_modules."""
    repo = tmp_path / "polyglot_repo"
    (repo / "crates" / "engine").mkdir(parents=True, exist_ok=True)
    (repo / "crates" / "engine" / "Cargo.toml").write_text('[package]\nname = "engine"\n', encoding="utf-8")
    (repo / "fractalpus-native").mkdir(parents=True, exist_ok=True)
    (repo / "fractalpus-native" / "main.blood").write_text("fn main() {}\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text('[project]\nname = "poly"\nversion = "1.0.0"\n', encoding="utf-8")
    (repo / ".ops" / "rsi").mkdir(parents=True, exist_ok=True)
    (repo / ".ops" / "rsi" / "scars_triaged_latest.json").write_text(
        '[{"title": "Windows NUL isatty trap"}]\n', encoding="utf-8"
    )
    (repo / ".ops" / "handoffs").mkdir(parents=True, exist_ok=True)
    (repo / ".ops" / "handoffs" / "shift_1.md").write_text("# Shift 1\n", encoding="utf-8")

    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "polyglot baseline")

    ctx = inspect_project_context(repo)
    assert "Python" in ctx.languages
    assert "Rust" in ctx.languages
    assert "Blood" in ctx.languages
    assert ctx.scar_count >= 1
    assert "Windows NUL isatty trap" in ctx.scar_titles
    assert ctx.shift_handoffs_count >= 1
    assert len(ctx.hot_modules) >= 1

    plan = generate_emergent_interview("brainstorm", ctx)
    focus_q = next(q for q in plan.rounds[0].questions if q.key == "focus_areas")
    joined = " ".join(focus_q.options)
    assert any(mod in joined for mod in ctx.hot_modules) or "Windows NUL isatty trap" in joined

