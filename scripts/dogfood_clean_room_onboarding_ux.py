#!/usr/bin/env python3
"""Real Clean-Room Fresh-Repo Dogfood Crucible for Fractalpus Onboarding & UX.

Validates:
  1. greenfield_clean_room — 0-commit fresh git repo init/doctor/status without API keys
  2. brownfield_clean_room — existing multi-language repo init + emergent_interview + status
  3. agent_ergonomics      — launch-sniper --issue without --epic, Ghost Hands false-positive
                             & true-positive routing, sidebar title hygiene, SmartScript filtering
  4. readme_dual_surface   — zero broken [cmd](slashCommand;cmd) GitHub links and <= 86 char
                             lines inside copy-paste prompt code fences
  5. pp_auto_invoke        — fractalpus prompt save auto-converts /cmd and `/cmd` to
                             [cmd](slashCommand;cmd) while preserving paths & fenced code blocks
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

REPO_ROOT_DEFAULT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT_DEFAULT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT_DEFAULT))

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_SLASH_COMMAND_LINK_RE = re.compile(r"\[[^\]]+\]\(slashCommand;[^)]+\)")
_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})\s*([A-Za-z0-9_+-]*)\s*$")
_PROMPT_FENCE_LANGS = frozenset({"", "text", "txt", "markdown", "md", "prompt"})
_MAX_PROMPT_LINE_LEN = 86


def _clean_env(repo_root: Path) -> dict[str, str]:
    """Build a subprocess environment with API keys removed and repo_root on PYTHONPATH."""
    env = dict(os.environ)
    for key in ("OPENROUTER_API_KEY", "JEV_API_KEY"):
        env.pop(key, None)
    existing_pp = env.get("PYTHONPATH", "")
    root_str = str(repo_root.resolve())
    env["PYTHONPATH"] = f"{root_str}{os.pathsep}{existing_pp}" if existing_pp else root_str
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _run_cmd(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess silently on Windows via windows_silent_subprocess_kwargs."""
    return subprocess.run(
        argv,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )


def _check_git_porcelain_no_ops_noise(repo_dir: Path, env: dict[str, str]) -> tuple[bool, list[str]]:
    """Verify git status --porcelain has zero .ops/ or worktrees/ untracked/modified noise."""
    res = _run_cmd(["git", "status", "--porcelain"], cwd=repo_dir, env=env)
    if res.returncode != 0:
        return False, [f"git status failed (rc={res.returncode}): {res.stderr.strip()}"]
    noisy: list[str] = []
    for raw_line in res.stdout.splitlines():
        if not raw_line.strip():
            continue
        path_part = raw_line[3:].strip().replace("\\", "/")
        if (
            path_part in (".ops", "worktrees")
            or path_part.startswith((".ops/", "worktrees/"))
            or "/.ops/" in path_part
            or "/worktrees/" in path_part
        ):
            noisy.append(raw_line)
    return len(noisy) == 0, noisy


def check_greenfield_clean_room(repo_root: Path) -> dict[str, Any]:
    """Check 1: 0-commit fresh git repo init, clean git status, doctor, and status."""
    name = "greenfield_clean_room"
    env = _clean_env(repo_root)
    try:
        with tempfile.TemporaryDirectory(prefix="fp_dogfood_green_") as tmp:
            tmp_dir = Path(tmp)
            init_git = _run_cmd(["git", "init"], cwd=tmp_dir, env=env)
            if init_git.returncode != 0:
                return {
                    "name": name,
                    "ok": False,
                    "detail": f"git init failed (rc={init_git.returncode}): {init_git.stderr.strip()}",
                }

            fp_init = _run_cmd(
                [sys.executable, "-B", "-m", "fractalpus", "init", "--yes"],
                cwd=tmp_dir,
                env=env,
            )
            if fp_init.returncode != 0:
                return {
                    "name": name,
                    "ok": False,
                    "detail": (
                        f"fractalpus init --yes failed (rc={fp_init.returncode}): "
                        f"{(fp_init.stderr or fp_init.stdout).strip()[:400]}"
                    ),
                }

            clean_ok, noisy = _check_git_porcelain_no_ops_noise(tmp_dir, env)
            if not clean_ok:
                return {
                    "name": name,
                    "ok": False,
                    "detail": f"git status --porcelain leaked .ops/ or worktrees/ noise: {noisy}",
                }

            fp_doctor = _run_cmd(
                [sys.executable, "-B", "-m", "fractalpus", "doctor"],
                cwd=tmp_dir,
                env=env,
            )
            if fp_doctor.returncode != 0:
                return {
                    "name": name,
                    "ok": False,
                    "detail": (
                        f"fractalpus doctor failed (rc={fp_doctor.returncode}): "
                        f"{(fp_doctor.stderr or fp_doctor.stdout).strip()[:400]}"
                    ),
                }

            fp_status = _run_cmd(
                [sys.executable, "-B", "-m", "fractalpus", "status"],
                cwd=tmp_dir,
                env=env,
            )
            if fp_status.returncode != 0:
                return {
                    "name": name,
                    "ok": False,
                    "detail": (
                        f"fractalpus status failed (rc={fp_status.returncode}): "
                        f"{(fp_status.stderr or fp_status.stdout).strip()[:400]}"
                    ),
                }

        return {
            "name": name,
            "ok": True,
            "detail": "0-commit greenfield repo: init --yes, clean git status, doctor, and status all passed.",
        }
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
        return {"name": name, "ok": False, "detail": f"Unexpected error: {exc}"}


def check_brownfield_clean_room(repo_root: Path) -> dict[str, Any]:
    """Check 2: brownfield repo with app.py + index.js, init, emergent_interview, clean status."""
    name = "brownfield_clean_room"
    env = _clean_env(repo_root)
    try:
        with tempfile.TemporaryDirectory(prefix="fp_dogfood_brown_") as tmp:
            tmp_dir = Path(tmp)
            (tmp_dir / "app.py").write_text(
                '"""Sample Python app."""\n\ndef main() -> None:\n    print("hello")\n',
                encoding="utf-8",
            )
            (tmp_dir / "pyproject.toml").write_text(
                '[project]\nname = "sample-brownfield"\nversion = "0.1.0"\n',
                encoding="utf-8",
            )
            (tmp_dir / "index.js").write_text(
                'export function greet() {\n  return "hello";\n}\n',
                encoding="utf-8",
            )
            (tmp_dir / "package.json").write_text(
                '{"name": "sample-brownfield", "version": "0.1.0"}\n',
                encoding="utf-8",
            )

            for git_argv in (
                ["git", "init"],
                ["git", "config", "user.name", "Dogfood Bot"],
                ["git", "config", "user.email", "dogfood@example.invalid"],
                ["git", "add", "."],
                ["git", "commit", "-m", "Initial brownfield commit"],
            ):
                res = _run_cmd(git_argv, cwd=tmp_dir, env=env)
                if res.returncode != 0:
                    return {
                        "name": name,
                        "ok": False,
                        "detail": f"{' '.join(git_argv)} failed (rc={res.returncode}): {res.stderr.strip()}",
                    }

            fp_init = _run_cmd(
                [sys.executable, "-B", "-m", "fractalpus", "init", "--yes"],
                cwd=tmp_dir,
                env=env,
            )
            if fp_init.returncode != 0:
                return {
                    "name": name,
                    "ok": False,
                    "detail": (
                        f"fractalpus init --yes failed (rc={fp_init.returncode}): "
                        f"{(fp_init.stderr or fp_init.stdout).strip()[:400]}"
                    ),
                }

            # Run emergent_interview context detection
            from fractalpus.skill_prefs import emergent_interview as ei

            if hasattr(ei, "inspect_project_context"):
                ctx = ei.inspect_project_context(tmp_dir)
                detected_langs = [str(lang).lower() for lang in getattr(ctx, "languages", ())]
            elif hasattr(ei, "detect_repo_context"):
                ctx = ei.detect_repo_context(tmp_dir)
                detected_langs = [str(lang).lower() for lang in getattr(ctx, "languages", ())]
            elif hasattr(ei, "build_repo_context"):
                ctx = ei.build_repo_context(tmp_dir)
                detected_langs = [str(lang).lower() for lang in getattr(ctx, "languages", ())]
            else:
                return {
                    "name": name,
                    "ok": False,
                    "detail": "emergent_interview exposes none of inspect_project_context/detect_repo_context/build_repo_context",
                }

            if not detected_langs:
                return {
                    "name": name,
                    "ok": False,
                    "detail": "emergent_interview context detection returned empty languages for app.py + index.js",
                }

            clean_ok, noisy = _check_git_porcelain_no_ops_noise(tmp_dir, env)
            if not clean_ok:
                return {
                    "name": name,
                    "ok": False,
                    "detail": f"git status --porcelain leaked .ops/ or worktrees/ noise: {noisy}",
                }

            fp_status = _run_cmd(
                [sys.executable, "-B", "-m", "fractalpus", "status"],
                cwd=tmp_dir,
                env=env,
            )
            if fp_status.returncode != 0:
                return {
                    "name": name,
                    "ok": False,
                    "detail": (
                        f"fractalpus status failed (rc={fp_status.returncode}): "
                        f"{(fp_status.stderr or fp_status.stdout).strip()[:400]}"
                    ),
                }

        return {
            "name": name,
            "ok": True,
            "detail": (
                f"Brownfield repo: init --yes, emergent_interview (langs={detected_langs}), "
                "clean git status, and fractalpus status all passed."
            ),
            "detected_languages": detected_langs,
        }
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
        return {"name": name, "ok": False, "detail": f"Unexpected error: {exc}"}


def check_agent_ergonomics(repo_root: Path) -> dict[str, Any]:
    """Check 3: launch-sniper --issue without --epic, Ghost Hands routing, sidebar title, SmartScripts."""
    name = "agent_ergonomics"
    failures: list[str] = []

    try:
        from fractalpus.bus._title_guard import format_sidebar_title
        from fractalpus.bus.launch_cells import cli as launch_cli
        from fractalpus.bus.launch_cells import single_prepare
        from fractalpus.bus.launch_cells.context_binding import (
            compact_capability_hints_header,
        )
        from fractalpus.bus.launch_cells.worktree_and_gh import (
            enrich_lane_with_ghost_hands_context,
        )

        lf_real = single_prepare._lf()
        org_bus = lf_real.resolve_org_bus(None)

        # 3a. launch-sniper --issue 5577 parses cleanly and prepare_launch_one_context sets
        #     epic_val == "5577" and raw_issue == "5577" WITHOUT --epic.
        parser = argparse.ArgumentParser(prog="fractalpus-bus")
        subparsers = parser.add_subparsers(dest="command")
        launch_cli.register_launch_commands(subparsers, org_bus_mod=org_bus)

        with tempfile.TemporaryDirectory(prefix="fp_dogfood_ergo_") as tmp:
            tmp_dir = Path(tmp)
            brief_path = tmp_dir / "brief.md"
            brief_path.write_text("# Sniper Brief\nFix CLI parser flag.\n", encoding="utf-8")
            out_dir = tmp_dir / "out"

            parsed = parser.parse_args(
                [
                    "launch-sniper",
                    "--slot",
                    "sniper_ux4",
                    "--title",
                    "Fix UX4 ergonomics",
                    "--brief-file",
                    str(brief_path),
                    "--issue",
                    "5577",
                    "--sniper-file",
                    "README.md",
                    "--no-worktree",
                    "--project-id",
                    "dogfood-clean-room-project",
                    "--repo-root",
                    str(repo_root),
                    "--output-dir",
                    str(out_dir),
                ]
            )
            if str(getattr(parsed, "issue", "")) != "5577":
                failures.append(f"launch-sniper parser did not capture --issue 5577 (got {parsed.issue!r})")

            with (
                patch.object(lf_real, "_resolve_lane_worktree_pool", return_value=None),
                patch.object(lf_real, "_enforce_prelaunch_disk_guard", return_value=(True, {})),
                patch.object(lf_real, "_provision_sniper_worktree", return_value=None),
                patch.object(lf_real, "_route_launch_model", return_value=("test-model", {})),
                patch.object(org_bus, "_enforce_gh_issue_binding", return_value=None, create=True),
                patch.object(org_bus, "_enforce_peer_swarm_fairness", return_value=None, create=True),
                patch.object(org_bus, "validate_gh_issue_binding", return_value=(True, ""), create=True),
                patch.object(org_bus, "_validate_gh_issue_binding", return_value=(True, ""), create=True),
                patch.object(
                    org_bus,
                    "verify_gh_issue_exists",
                    return_value=(True, {"number": 5577, "state": "OPEN"}),
                    create=True,
                ),
            ):
                ctx = single_prepare.prepare_launch_one_context(parsed, ob=org_bus)

            if "exit_code" in ctx:
                failures.append(f"prepare_launch_one_context exited early with {ctx}")
            else:
                epic_val = str(ctx.get("epic_val", ""))
                raw_issue = str(ctx.get("raw_issue", ""))
                is_sniper = ctx.get("is_sniper")
                if epic_val != "5577" or raw_issue != "5577" or is_sniper is not True:
                    failures.append(
                        f"prepare_launch_one_context expected epic_val=='5577', raw_issue=='5577', "
                        f"and is_sniper is True without --epic, got epic_val={epic_val!r}, "
                        f"raw_issue={raw_issue!r}, is_sniper={is_sniper!r}"
                    )

        # 3b. CLI/docs brief mentioning "browser" in boilerplate/disjointness must NOT auto-route Ghost Hands
        cli_brief = (
            "Update CLI argument parser and README docs.\n"
            "Disjointness note: do not touch browser automation modules or ghost hands files.\n"
        )
        _, cli_meta = enrich_lane_with_ghost_hands_context(
            prompt_text=cli_brief,
            title="Update CLI docs",
            tags=["l2", "docs"],
            slot="docs_lane",
        )
        if cli_meta.get("ghost_hands_auto_routed"):
            failures.append(
                f"CLI/docs brief falsely triggered ghost_hands_auto_routed: {cli_meta}"
            )

        # 3c. Genuine GUI brief MUST trigger Ghost Hands auto-routing
        gui_brief = "Open Chrome and click through checkout to verify the payment form."
        _, gui_meta = enrich_lane_with_ghost_hands_context(
            prompt_text=gui_brief,
            title="Verify checkout flow",
            tags=["l2", "qa"],
            slot="gui_lane",
        )
        if not gui_meta.get("ghost_hands_auto_routed"):
            failures.append(
                f"Genuine GUI brief failed to trigger ghost_hands_auto_routed: {gui_meta}"
            )

        # 3d. format_sidebar_title cleans noisy slot slug into human-readable title
        raw_slug = "v570_l1_ux_onboarding_overhaul_5573"
        cleaned_title = format_sidebar_title(raw_slug, prepend_level=False)
        if "_" in cleaned_title or not cleaned_title.strip() or cleaned_title == raw_slug:
            failures.append(
                f"format_sidebar_title failed to clean slug {raw_slug!r} -> {cleaned_title!r}"
            )

        # 3e. compact_capability_hints_header strips hashed worktree SmartScripts
        sample_header = (
            "## Capability Hints\n"
            "- SmartScripts active (3 core): git-status-check, "
            "pytest-q-tests-foo-dc1781708f6b, ruff-check-clean\n"
        )
        compacted = compact_capability_hints_header(sample_header)
        if "dc1781708f6b" in compacted or "pytest-q-tests-foo-dc1781708f6b" in compacted:
            failures.append(
                f"compact_capability_hints_header failed to strip hashed SmartScript: {compacted!r}"
            )
        if "git-status-check" not in compacted or "ruff-check-clean" not in compacted:
            failures.append(
                f"compact_capability_hints_header stripped valid core SmartScripts: {compacted!r}"
            )

    except (OSError, ValueError, RuntimeError, ImportError, KeyError, AttributeError) as exc:
        failures.append(f"Unexpected error: {exc}")

    if failures:
        return {"name": name, "ok": False, "detail": "; ".join(failures), "failures": failures}
    return {
        "name": name,
        "ok": True,
        "detail": (
            "Agent ergonomics passed: launch-sniper --issue 5577 sets epic_val & raw_issue, "
            "Ghost Hands routing precision verified, sidebar title & SmartScripts compacted."
        ),
    }


def check_readme_dual_surface(
    repo_root: Path,
    readme_path: Path | None = None,
) -> dict[str, Any]:
    """Check 4: Box A+Z Dual-Surface Law for README.md.

    - Outside copy-paste prompt fences: zero [cmd](slashCommand;cmd) links.
    - Inside copy-paste prompt fences (excluding ASCII diagrams):
      allow [cmd](slashCommand;cmd), reject bare /cmd for known commands,
      and enforce <= 86 chars/line.
    """
    name = "readme_dual_surface"
    target = readme_path if readme_path is not None else (repo_root / "README.md")
    if not target.is_file():
        return {"name": name, "ok": False, "detail": f"README not found: {target}"}

    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return {"name": name, "ok": False, "detail": f"Failed to read {target}: {exc}"}

    from scripts.slash_command_syntax_gate import (
        _compile_bare_slash_re,
        _load_commands,
        _mask_safe_spans,
    )

    bare_cmd_re = _compile_bare_slash_re(_load_commands(repo_root))

    broken_links: list[str] = []
    bare_prompt_cmds: list[str] = []
    long_prompt_lines: list[str] = []

    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_is_prompt = False
    fence_buf: list[tuple[int, str]] = []

    for lineno, line in enumerate(lines, start=1):
        if not in_fence:
            for match in _SLASH_COMMAND_LINK_RE.finditer(line):
                broken_links.append(f"L{lineno}: {match.group(0)}")
            m = _FENCE_OPEN_RE.match(line)
            if m:
                marker, lang = m.group(1), m.group(2).lower()
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                fence_is_prompt = lang in _PROMPT_FENCE_LANGS
                fence_buf = []
        else:
            stripped = line.strip()
            if (
                stripped
                and set(stripped) == {fence_char}
                and len(stripped) >= fence_len
            ):
                if fence_is_prompt:
                    body = "\n".join(text for _, text in fence_buf)
                    is_diagram = (
                        "└──" in body
                        or "├──" in body
                        or ("L0 (" in body and "-> L1 (" in body and "-> L2 (" in body)
                    )
                    if not is_diagram:
                        for buf_lineno, buf_line in fence_buf:
                            masked = _mask_safe_spans(buf_line)
                            for bare_match in bare_cmd_re.finditer(masked):
                                bare_prompt_cmds.append(
                                    f"L{buf_lineno}: /{bare_match.group('cmd')}"
                                )
                            if len(buf_line) > _MAX_PROMPT_LINE_LEN:
                                long_prompt_lines.append(
                                    f"L{buf_lineno} ({len(buf_line)} chars > {_MAX_PROMPT_LINE_LEN}): "
                                    f"{buf_line[:60]}..."
                                )
                    else:
                        for buf_lineno, buf_line in fence_buf:
                            for match in _SLASH_COMMAND_LINK_RE.finditer(buf_line):
                                broken_links.append(f"L{buf_lineno}: {match.group(0)}")
                else:
                    for buf_lineno, buf_line in fence_buf:
                        for match in _SLASH_COMMAND_LINK_RE.finditer(buf_line):
                            broken_links.append(f"L{buf_lineno}: {match.group(0)}")
                in_fence = False
                fence_is_prompt = False
                fence_buf = []
                continue
            fence_buf.append((lineno, line))

    violations: list[str] = []
    if broken_links:
        violations.append(
            f"Found {len(broken_links)} broken slashCommand links outside prompt fences: "
            f"{', '.join(broken_links[:5])}"
        )
    if bare_prompt_cmds:
        violations.append(
            f"Found {len(bare_prompt_cmds)} bare /cmd references inside prompt fences: "
            f"{', '.join(bare_prompt_cmds[:5])}"
        )
    if long_prompt_lines:
        violations.append(
            f"Found {len(long_prompt_lines)} prompt-fence lines > {_MAX_PROMPT_LINE_LEN} chars: "
            f"{', '.join(long_prompt_lines[:5])}"
        )

    if violations:
        return {
            "name": name,
            "ok": False,
            "detail": "; ".join(violations),
            "broken_links": broken_links,
            "bare_prompt_cmds": bare_prompt_cmds,
            "long_prompt_lines": long_prompt_lines,
        }
    return {
        "name": name,
        "ok": True,
        "detail": (
            f"{target.name}: Box A+Z Dual-Surface Law clean (zero broken slashCommand links "
            f"outside prompt fences, zero bare /cmd inside prompt fences, and all prompt-fence "
            f"lines <= {_MAX_PROMPT_LINE_LEN} chars)."
        ),
    }


def check_pp_auto_invoke(repo_root: Path) -> dict[str, Any]:
    """Check 5: fractalpus prompt save auto-converts /cmd and `/cmd` while preserving paths & fences."""
    name = "pp_auto_invoke"
    env = _clean_env(repo_root)
    sample_prompt = (
        "First run `/upgrade` to update, then /brainstorm the architecture.\n"
        "Use /usr/bin/python for scripts.\n"
        "```bash\n"
        "/status\n"
        "```\n"
    )
    try:
        with tempfile.TemporaryDirectory(prefix="fp_dogfood_pp_") as tmp:
            tmp_dir = Path(tmp)
            res = _run_cmd(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "fractalpus",
                    "prompt",
                    "save",
                    "dogfood-sample",
                    "--text",
                    sample_prompt,
                    "--repo-root",
                    str(tmp_dir),
                    "--json",
                ],
                cwd=tmp_dir,
                env=env,
            )
            if res.returncode != 0:
                return {
                    "name": name,
                    "ok": False,
                    "detail": (
                        f"fractalpus prompt save failed (rc={res.returncode}): "
                        f"{(res.stderr or res.stdout).strip()[:400]}"
                    ),
                }

            payload = json.loads(res.stdout)
            prompt_info = payload.get("prompt") or {}
            saved_path_str = str(prompt_info.get("path") or "")
            if not saved_path_str or not Path(saved_path_str).is_file():
                return {
                    "name": name,
                    "ok": False,
                    "detail": f"Saved prompt file not found from JSON output: {payload}",
                }

            saved_text = Path(saved_path_str).read_text(encoding="utf-8")
            failures: list[str] = []
            if "[upgrade](slashCommand;upgrade)" not in saved_text:
                failures.append("missing [upgrade](slashCommand;upgrade)")
            if "[brainstorm](slashCommand;brainstorm)" not in saved_text:
                failures.append("missing [brainstorm](slashCommand;brainstorm)")
            if "/usr/bin/python" not in saved_text:
                failures.append("/usr/bin/python was altered or removed")
            if "```bash\n/status\n```" not in saved_text.replace("\r\n", "\n"):
                failures.append("fenced code block containing /status was altered")

            if failures:
                return {
                    "name": name,
                    "ok": False,
                    "detail": f"prompt save auto-invoke check failed: {'; '.join(failures)}",
                    "saved_text": saved_text,
                }

        return {
            "name": name,
            "ok": True,
            "detail": (
                "fractalpus prompt save converted `/upgrade` and /brainstorm while preserving "
                "/usr/bin/python and fenced /status."
            ),
        }
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
        return {"name": name, "ok": False, "detail": f"Unexpected error: {exc}"}


def run_checks(
    scope: str = "all",
    *,
    repo_root: Path | None = None,
    readme_path: Path | None = None,
) -> dict[str, Any]:
    """Run the selected dogfood crucible checks and return a structured summary dict."""
    resolved_root = (repo_root or REPO_ROOT_DEFAULT).resolve()
    checks: list[dict[str, Any]] = []

    if scope == "clean-room":
        checks.append(check_greenfield_clean_room(resolved_root))
        checks.append(check_brownfield_clean_room(resolved_root))
    elif scope == "ergonomics":
        checks.append(check_agent_ergonomics(resolved_root))
    elif scope == "all":
        checks.append(check_greenfield_clean_room(resolved_root))
        checks.append(check_brownfield_clean_room(resolved_root))
        checks.append(check_agent_ergonomics(resolved_root))
        checks.append(check_readme_dual_surface(resolved_root, readme_path=readme_path))
        checks.append(check_pp_auto_invoke(resolved_root))
    else:
        raise ValueError(f"Unsupported scope: {scope!r}")

    overall_ok = all(bool(c.get("ok")) for c in checks)
    return {
        "ok": overall_ok,
        "scope": scope,
        "checks": checks,
    }


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Clean-room fresh-repo dogfood crucible for Fractalpus onboarding & UX."
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit structured JSON summary.",
    )
    parser.add_argument(
        "--scope",
        choices=("all", "ergonomics", "clean-room"),
        default="all",
        help="Subset of checks to run (default: all).",
    )
    parser.add_argument(
        "--readme-path",
        default=None,
        help="Optional README path for Check 4 (defaults to <repo_root>/README.md).",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Optional repository root path (defaults to detected repo root).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    repo_root = Path(args.repo_root).resolve() if args.repo_root else REPO_ROOT_DEFAULT
    readme_path = Path(args.readme_path).resolve() if args.readme_path else None

    result = run_checks(
        scope=args.scope,
        repo_root=repo_root,
        readme_path=readme_path,
    )

    if args.json_output:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        for chk in result["checks"]:
            status = "PASS" if chk.get("ok") else "FAIL"
            print(f"[{status}] {chk['name']}: {chk['detail']}")
        if not result["ok"]:
            failed = [c["name"] for c in result["checks"] if not c.get("ok")]
            print(f"Dogfood crucible FAILED ({len(failed)}): {', '.join(failed)}", file=sys.stderr)

    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
