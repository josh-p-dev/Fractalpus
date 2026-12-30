"""Behavioral E2E tests for the Fractalpus PR Bot GitHub Action."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

try:
    import yaml
except ImportError:  # pragma: no cover - minimal stdlib-only CI runner
    yaml = None

REPO_ROOT = Path(__file__).resolve().parent.parent
ACTION_YML = REPO_ROOT / "action.yml"
E2E_WORKFLOW_YML = REPO_ROOT / ".github" / "workflows" / "fractalpus-action-e2e.yml"

EXPECTED_INPUTS = {
    "command",
    "comment-body",
    "author",
    "author-association",
    "pr-number",
    "allowed-associations",
    "dry-run",
    "post-comment",
    "github-token",
    "python-version",
    "working-directory",
}

EXPECTED_OUTPUTS = {
    "triggered",
    "command",
    "authorized",
    "status",
    "hygiene-passed",
    "response-markdown",
    "response-json",
}

BOT_MARKER = "<!-- fractalpus-bot:v1 -->"


def _load_yaml(path: Path) -> dict[str, Any]:
    assert yaml is not None, "PyYAML is required to parse YAML files"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"Expected YAML mapping in {path}"
    return data


def _parse_github_output(content: str) -> dict[str, str]:
    """Parse GitHub Actions GITHUB_OUTPUT format (single-line and heredoc)."""
    outputs: dict[str, str] = {}
    lines = content.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line:
            i += 1
            continue
        if "<<" in line:
            key, delimiter = line.split("<<", 1)
            value_lines: list[str] = []
            i += 1
            while i < len(lines) and lines[i] != delimiter:
                value_lines.append(lines[i])
                i += 1
            assert i < len(lines), f"Unterminated heredoc for key {key!r}"
            outputs[key] = "\n".join(value_lines)
        else:
            assert "=" in line, f"Malformed GITHUB_OUTPUT line: {line!r}"
            key, value = line.split("=", 1)
            outputs[key] = value
        i += 1
    return outputs


def _run_bot_cli(
    tmp_path: Path,
    *,
    comment_body: str = "",
    author: str = "maintainer",
    author_association: str = "OWNER",
    pr_number: str = "42",
    dry_run: str = "true",
    post_comment: str = "false",
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    output_file = tmp_path / "github_output.txt"
    output_file.write_text("", encoding="utf-8")

    env = os.environ.copy()
    env.update(
        {
            "PYTHONPATH": str(REPO_ROOT),
            "GITHUB_OUTPUT": str(output_file),
            "FRACTALPUS_COMMENT_BODY": comment_body,
            "FRACTALPUS_AUTHOR": author,
            "FRACTALPUS_AUTHOR_ASSOCIATION": author_association,
            "FRACTALPUS_PR_NUMBER": pr_number,
            "FRACTALPUS_DRY_RUN": dry_run,
            "FRACTALPUS_POST_COMMENT": post_comment,
            "FRACTALPUS_WORKING_DIRECTORY": str(REPO_ROOT),
            "FRACTALPUS_COMMAND": "",
        }
    )
    # Remove any ambient event path so CLI uses the explicit test inputs.
    env.pop("GITHUB_EVENT_PATH", None)
    if extra_env:
        env.update(extra_env)

    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.github_bot"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    outputs = _parse_github_output(output_file.read_text(encoding="utf-8"))
    return proc, outputs


# ---------------------------------------------------------------------------
# 1. action.yml schema & security validation
# ---------------------------------------------------------------------------


@pytest.mark.skipif(yaml is None, reason="PyYAML not installed")
def test_action_yml_schema_and_marketplace_metadata() -> None:
    assert ACTION_YML.is_file(), "action.yml must exist at repository root"
    action = _load_yaml(ACTION_YML)

    for field in ("name", "description", "author"):
        assert isinstance(action.get(field), str) and action[field].strip(), (
            f"action.yml missing non-empty {field!r}"
        )

    branding = action.get("branding")
    assert isinstance(branding, dict)
    assert isinstance(branding.get("icon"), str) and branding["icon"].strip()
    assert isinstance(branding.get("color"), str) and branding["color"].strip()

    runs = action.get("runs")
    assert isinstance(runs, dict)
    assert runs.get("using") == "composite"
    steps = runs.get("steps")
    assert isinstance(steps, list) and steps

    inputs = action.get("inputs")
    assert isinstance(inputs, dict)
    assert EXPECTED_INPUTS.issubset(inputs)

    outputs = action.get("outputs")
    assert isinstance(outputs, dict)
    assert EXPECTED_OUTPUTS.issubset(outputs)


@pytest.mark.skipif(yaml is None, reason="PyYAML not installed")
def test_action_yml_no_direct_comment_shell_interpolation() -> None:
    action = _load_yaml(ACTION_YML)
    steps = action["runs"]["steps"]
    forbidden_patterns = (
        re.compile(r"\$\{\{\s*github\.event\.comment\.body\s*\}\}"),
        re.compile(r"\$\{\{\s*inputs\.comment-body\s*\}\}"),
    )

    for step in steps:
        run_script = step.get("run")
        if not isinstance(run_script, str):
            continue
        for pattern in forbidden_patterns:
            assert not pattern.search(run_script), (
                f"Unsafe shell interpolation {pattern.pattern!r} in step {step.get('name')!r}"
            )


# ---------------------------------------------------------------------------
# 2. E2E workflow validation
# ---------------------------------------------------------------------------


@pytest.mark.skipif(yaml is None, reason="PyYAML not installed")
def test_e2e_workflow_triggers_and_self_test() -> None:
    assert E2E_WORKFLOW_YML.is_file(), "fractalpus-action-e2e.yml must exist"
    workflow = _load_yaml(E2E_WORKFLOW_YML)

    # PyYAML 1.1 parses bare `on` as boolean True.
    triggers = workflow.get("on")
    if triggers is None:
        triggers = workflow.get(True)
    assert isinstance(triggers, dict)

    assert "workflow_dispatch" in triggers
    pr_trigger = triggers.get("pull_request")
    assert isinstance(pr_trigger, dict)
    paths = pr_trigger.get("paths")
    assert isinstance(paths, list)
    assert "action.yml" in paths
    assert "fractalpus/github_bot/**" in paths

    jobs = workflow.get("jobs")
    assert isinstance(jobs, dict) and jobs
    all_steps = [
        step
        for job in jobs.values()
        if isinstance(job, dict)
        for step in job.get("steps", [])
        if isinstance(step, dict)
    ]
    assert any(step.get("uses") == "./" for step in all_steps), (
        "E2E workflow must invoke `uses: ./` self-test"
    )


# ---------------------------------------------------------------------------
# 3. Command parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["review", "triage", "fix"])
def test_parse_command_supported_commands(command: str) -> None:
    from fractalpus.github_bot.parser import parse_command

    parsed = parse_command(f"@fractalpus {command}")
    assert parsed.triggered is True
    assert parsed.command == command
    assert parsed.reason == "parsed"


def test_parse_command_case_insensitive() -> None:
    from fractalpus.github_bot.parser import parse_command

    parsed = parse_command("@Fractalpus REVIEW")
    assert parsed.triggered is True
    assert parsed.command == "review"


@pytest.mark.parametrize(
    ("text", "expected_scope", "expected_dry_run"),
    [
        ("@fractalpus review --scope fractalpus/github_bot", "fractalpus/github_bot", False),
        ("@fractalpus triage --scope=docs/ --dry-run", "docs/", True),
        ("@fractalpus fix --dry-run --scope=src/core", "src/core", True),
    ],
)
def test_parse_command_flags(
    text: str, expected_scope: str, expected_dry_run: bool
) -> None:
    from fractalpus.github_bot.parser import parse_command

    parsed = parse_command(text)
    assert parsed.triggered is True
    assert parsed.args.get("scope") == expected_scope
    assert bool(parsed.args.get("dry_run")) is expected_dry_run


def test_parse_command_multiline_with_prose() -> None:
    from fractalpus.github_bot.parser import parse_command

    comment = (
        "Thanks for putting this PR together!\n\n"
        "Please take a quick look:\n"
        "@fractalpus review --scope fractalpus/github_bot --dry-run\n\n"
        "Let me know if you see any concerns."
    )
    parsed = parse_command(comment)
    assert parsed.triggered is True
    assert parsed.command == "review"
    assert parsed.args.get("scope") == "fractalpus/github_bot"
    assert parsed.args.get("dry_run") is True


@pytest.mark.parametrize(
    "comment",
    [
        "```markdown\n@fractalpus review\n```",
        "~~~\n@fractalpus fix\n~~~",
        "You can run `@fractalpus triage` in a comment.",
        "Just a normal review comment with no mention.",
    ],
)
def test_parse_command_ignores_code_and_non_mentions(comment: str) -> None:
    from fractalpus.github_bot.parser import parse_command

    parsed = parse_command(comment)
    assert parsed.triggered is False


def test_parse_command_ignores_self_loop_marker() -> None:
    from fractalpus.github_bot.parser import parse_command

    comment = f"@fractalpus review\n\n{BOT_MARKER}"
    parsed = parse_command(comment)
    assert parsed.triggered is False
    assert parsed.reason == "self_loop_marker"


# ---------------------------------------------------------------------------
# 4. Permissions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("association", ["OWNER", "MEMBER", "COLLABORATOR"])
@pytest.mark.parametrize("command", ["review", "triage", "fix"])
def test_check_permission_allows_trusted_associations(
    association: str, command: str
) -> None:
    from fractalpus.github_bot.permissions import check_permission

    result = check_permission("maintainer", association, command)
    assert result.authorized is True
    assert result.author == "maintainer"
    assert result.author_association == association


@pytest.mark.parametrize(
    "association",
    ["NONE", "FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER", "CONTRIBUTOR"],
)
@pytest.mark.parametrize("command", ["review", "triage", "fix"])
def test_check_permission_denies_untrusted_associations(
    association: str, command: str
) -> None:
    from fractalpus.github_bot.permissions import check_permission

    result = check_permission("outside-user", association, command)
    assert result.authorized is False
    assert result.reason
    synthetic_token = "ghp_" + "Z" * 30
    assert synthetic_token not in result.reason


@pytest.mark.parametrize(
    ("login", "is_bot"),
    [
        ("dependabot[bot]", False),
        ("github-actions[bot]", False),
        ("fractalpus-bot", False),
        ("custom-automation", True),
    ],
)
def test_check_permission_blocks_bots(login: str, is_bot: bool) -> None:
    from fractalpus.github_bot.permissions import check_permission

    result = check_permission(login, "OWNER", "review", is_bot=is_bot)
    assert result.authorized is False
    assert result.reason


# ---------------------------------------------------------------------------
# 5. Bucket-A hygiene
# ---------------------------------------------------------------------------


def test_scan_and_redact_blocks_dynamic_secrets_and_local_paths() -> None:
    from fractalpus.github_bot.hygiene import scan_and_redact

    gh_token = "ghp_" + "A" * 30
    sk_token = "sk-" + "x" * 32
    win_path = "C:\\Users\\" + "someone\\secret.txt"
    payload = f"token={gh_token} key={sk_token} path={win_path}"

    result = scan_and_redact(payload)
    assert result.passed is False
    blocking = [f for f in result.findings if f.blocking]
    assert len(blocking) >= 3

    for raw in (gh_token, sk_token, win_path):
        assert raw not in result.sanitized_text
        for finding in result.findings:
            assert raw not in finding.redacted_match
            assert raw not in finding.message


def test_scan_and_redact_allows_clean_comments_and_placeholders() -> None:
    from fractalpus.github_bot.hygiene import scan_and_redact

    text = "Run tests from /home/<user>/project after reviewing docs/github-action.md."
    result = scan_and_redact(text)
    assert result.passed is True
    assert result.sanitized_text == text


# ---------------------------------------------------------------------------
# 6. Formatter
# ---------------------------------------------------------------------------


def test_format_response_markdown_includes_marker_status_and_details() -> None:
    from fractalpus.github_bot.formatter import format_response_markdown

    markdown = format_response_markdown(
        {
            "triggered": True,
            "command": "review",
            "authorized": True,
            "status": "ok",
            "hygiene_passed": True,
            "details": {"scope": "fractalpus/github_bot", "dry_run": True},
        }
    )
    assert BOT_MARKER in markdown
    assert "review" in markdown
    assert "ok" in markdown
    assert "<details>" in markdown


# ---------------------------------------------------------------------------
# 7. Real subprocess E2E (`python -m fractalpus.github_bot`)
# ---------------------------------------------------------------------------


def test_cli_e2e_authorized_review_dry_run(tmp_path: Path) -> None:
    proc, outputs = _run_bot_cli(
        tmp_path,
        comment_body="@fractalpus review --dry-run",
        author="maintainer",
        author_association="OWNER",
        dry_run="true",
    )
    assert proc.returncode == 0, proc.stderr
    assert EXPECTED_OUTPUTS.issubset(outputs)
    assert outputs["triggered"] == "true"
    assert outputs["command"] == "review"
    assert outputs["authorized"] == "true"
    assert outputs["status"] == "ok"
    assert outputs["hygiene-passed"] == "true"
    assert outputs["response-markdown"].strip()
    assert BOT_MARKER in outputs["response-markdown"]

    payload = json.loads(outputs["response-json"])
    assert payload["command"] == "review"
    stdout_payload = json.loads(proc.stdout)
    assert stdout_payload["status"] == "ok"


def test_cli_e2e_authorized_triage_dry_run(tmp_path: Path) -> None:
    proc, outputs = _run_bot_cli(
        tmp_path,
        comment_body="@fractalpus triage",
        author="member",
        author_association="MEMBER",
        dry_run="true",
    )
    assert proc.returncode == 0, proc.stderr
    assert EXPECTED_OUTPUTS.issubset(outputs)
    assert outputs["command"] == "triage"
    assert outputs["authorized"] == "true"


def test_cli_e2e_unauthorized_fix_denied(tmp_path: Path) -> None:
    proc, outputs = _run_bot_cli(
        tmp_path,
        comment_body="@fractalpus fix",
        author="outside-user",
        author_association="NONE",
        dry_run="true",
    )
    assert proc.returncode == 0, proc.stderr
    assert EXPECTED_OUTPUTS.issubset(outputs)
    assert outputs["authorized"] == "false"
    assert outputs["status"] == "denied"


def test_cli_e2e_non_mention_ignored(tmp_path: Path) -> None:
    proc, outputs = _run_bot_cli(
        tmp_path,
        comment_body="Looks good to me!",
        author="maintainer",
        author_association="OWNER",
        dry_run="true",
    )
    assert proc.returncode == 0, proc.stderr
    assert EXPECTED_OUTPUTS.issubset(outputs)
    assert outputs["triggered"] == "false"
    assert outputs["status"] == "ignored"


def test_cli_e2e_blocks_and_redacts_secret_token(tmp_path: Path) -> None:
    synthetic_secret = "ghp_" + "B" * 30
    proc, outputs = _run_bot_cli(
        tmp_path,
        comment_body=f"@fractalpus review {synthetic_secret}",
        author="maintainer",
        author_association="OWNER",
        dry_run="true",
    )
    assert proc.returncode == 0, proc.stderr
    assert EXPECTED_OUTPUTS.issubset(outputs)
    assert outputs["hygiene-passed"] == "false"
    assert outputs["status"] == "blocked"
    assert synthetic_secret not in proc.stdout
    for value in outputs.values():
        assert synthetic_secret not in value


@pytest.mark.skipif(yaml is None, reason="PyYAML not installed")
def test_cli_output_keys_match_action_yml() -> None:
    action = _load_yaml(ACTION_YML)
    action_output_keys = set(action["outputs"].keys())
    assert action_output_keys == EXPECTED_OUTPUTS
