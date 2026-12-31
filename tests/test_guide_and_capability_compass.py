"""Behavioral and live entrypoint tests for the /guide skill and Dynamic Capability Compass."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
SESSION_START_HOOK = WORKTREE_ROOT / "hooks" / "session_start.py"
GUIDE_SKILL = WORKTREE_ROOT / "skills" / "guide" / "SKILL.md"


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Parse simple YAML frontmatter without requiring PyYAML."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, text
    meta: dict[str, str] = {}
    for line in lines[1:end_idx]:
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        meta[key.strip()] = value.strip().strip('"').strip("'")
    body = "\n".join(lines[end_idx + 1 :])
    return meta, body


def _make_subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{WORKTREE_ROOT}{os.pathsep}{existing}" if existing else str(WORKTREE_ROOT)
    return env


def test_surface_catalog_cli_live(tmp_path: Path) -> None:
    tmp_repo = tmp_path / "sample_repo"
    (tmp_repo / ".ops" / "prompts").mkdir(parents=True)
    (tmp_repo / ".ops" / "smartscripts").mkdir(parents=True)
    (tmp_repo / ".ops" / "prompts" / "custom_mode.md").write_text(
        "---\ndescription: Custom repo prompt preset\n---\nActivate custom mode.\n",
        encoding="utf-8",
    )
    (tmp_repo / ".ops" / "smartscripts" / "demo_pack.md").write_text(
        "# Demo SmartScript\n",
        encoding="utf-8",
    )
    (tmp_repo / ".ops" / "capability_ledger.json").write_text(
        json.dumps({"invoked": ["brainstorm"], "count": 1}),
        encoding="utf-8",
    )

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.capability_discovery",
            "--surface-catalog",
            "--repo-root",
            str(tmp_repo),
        ],
        cwd=str(WORKTREE_ROOT),
        env=_make_subprocess_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"CLI failed: {proc.stderr}"
    raw_output = proc.stdout
    home_str = str(Path.home())
    assert home_str not in raw_output, "Serialized catalog leaked machine-local home path"

    catalog: dict[str, Any] = json.loads(raw_output)
    skill_names = {entry.get("name") for entry in catalog.get("skills", []) if isinstance(entry, dict)}
    assert "guide" in skill_names

    smartscripts_raw = json.dumps(catalog.get("smartscripts", []))
    assert "demo_pack" in smartscripts_raw

    prompt_names = {
        entry.get("name") for entry in catalog.get("prompt_presets", []) if isinstance(entry, dict)
    }
    assert "custom_mode" in prompt_names

    repo_context = catalog.get("repo_context", {})
    assert isinstance(repo_context, dict)
    assert "brainstorm" in json.dumps(repo_context)

    recommended = catalog.get("recommended_untapped", [])
    assert isinstance(recommended, list) and recommended
    slash_cmds_seen: set[str] = set()
    for entry in recommended:
        assert isinstance(entry, dict)
        launch_cmd = entry.get("launch_command", "")
        assert isinstance(launch_cmd, str)
        assert not re.search(r"(?<![A-Za-z0-9;])/guide\b", launch_cmd), (
            f"Bare /guide found in launch_command: {launch_cmd}"
        )
        assert not re.search(r"(?<![A-Za-z0-9;])/megaswarm\b", launch_cmd), (
            f"Bare /megaswarm found in launch_command: {launch_cmd}"
        )
        for match in re.finditer(r"\[([A-Za-z0-9_-]+)\]\(slashCommand;\1\)", launch_cmd):
            slash_cmds_seen.add(match.group(1))
    assert "guide" in slash_cmds_seen or any(
        "[guide](slashCommand;guide)" in str(e.get("launch_command", "")) for e in recommended if isinstance(e, dict)
    )
    assert not any(
        cmd.startswith("/") for cmd in slash_cmds_seen
    ), f"Slash command links must not have leading '/': {slash_cmds_seen}"


def test_capability_compass_token_budget(tmp_path: Path) -> None:
    if str(WORKTREE_ROOT) not in sys.path:
        sys.path.insert(0, str(WORKTREE_ROOT))

    from fractalpus.capability_discovery import (
        estimate_tokens,
        render_capability_compass,
    )

    tmp_plugin = tmp_path / "plugin"
    tmp_repo = tmp_path / "repo"
    (tmp_plugin / "skills").mkdir(parents=True)
    (tmp_repo / ".ops" / "prompts").mkdir(parents=True)

    for i in range(150):
        skill_dir = tmp_plugin / "skills" / f"synth_{i}"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: synth_{i}\ndescription: Synthetic skill number {i} for token budget testing.\n---\nBody {i}\n",
            encoding="utf-8",
        )

    for i in range(100):
        (tmp_repo / ".ops" / "prompts" / f"p_{i}.md").write_text(
            f"Synthetic prompt preset {i}.\n",
            encoding="utf-8",
        )

    out = render_capability_compass(tmp_repo, plugin_root=tmp_plugin, max_tokens=240)
    assert isinstance(out, str) and out.strip()
    assert estimate_tokens(out) < 250
    assert "[guide](slashCommand;guide)" in out
    assert not re.search(r"(?<![A-Za-z0-9;])/guide\b", out), f"Bare /guide found in compass: {out}"
    assert re.search(r"\[([A-Za-z0-9_-]+)\]\(slashCommand;\1\)", out), (
        f"Expected at least one [cmd](slashCommand;cmd) trigger in compass: {out}"
    )


def test_session_start_hook_self_test_and_compass(tmp_path: Path) -> None:
    self_test = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(SESSION_START_HOOK), "--self-test"],
        cwd=str(WORKTREE_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert self_test.returncode == 0, f"--self-test failed: {self_test.stderr}\n{self_test.stdout}"

    tmp_ws = tmp_path / "ws"
    ops_dir = tmp_ws / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "MISSION.json").write_text(
        json.dumps(
            {
                "status": "active",
                "title": "Compass test mission",
                "scope_repo": str(tmp_ws),
            }
        ),
        encoding="utf-8",
    )
    (ops_dir / "CURRENT.md").write_text("# Current\nActive session.\n", encoding="utf-8")

    payload = json.dumps({"cwd": str(tmp_ws), "workspacePaths": [str(tmp_ws)]})
    proc = subprocess.run(
        [sys.executable, str(SESSION_START_HOOK)],
        cwd=str(WORKTREE_ROOT),
        env=_make_subprocess_env(),
        input=payload,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"session_start hook failed: {proc.stderr}"

    data = json.loads(proc.stdout)
    inject_steps = data.get("injectSteps")
    if isinstance(inject_steps, list) and inject_steps and isinstance(inject_steps[0], dict):
        sys_msg = inject_steps[0].get("systemMessage", {}).get("systemMessage", "")
    else:
        sys_msg = ""
    if not sys_msg:
        sys_msg = data.get("systemMessage", "")
    assert "[CAPABILITY COMPASS]" in sys_msg
    assert "[guide](slashCommand;guide)" in sys_msg

    home_str = str(Path.home())
    compass_lines = [line for line in sys_msg.splitlines() if "CAPABILITY COMPASS" in line]
    assert compass_lines
    for line in compass_lines:
        assert home_str not in line, "Compass line leaked machine-local home path"


def test_guide_skill_frontmatter_and_references() -> None:
    assert GUIDE_SKILL.is_file(), f"Missing guide skill: {GUIDE_SKILL}"
    content = GUIDE_SKILL.read_text(encoding="utf-8")
    meta, body = _parse_frontmatter(content)

    assert meta.get("name") == "guide"
    assert meta.get("description", "").strip()
    assert "[guide](slashCommand;guide)" in body
    assert "[<cmd>](slashCommand;<cmd>)" in body
    assert "--surface-catalog" in body
    assert "emergent_interview.py" in body
    assert "ask_question" in body
