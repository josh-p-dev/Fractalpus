"""Behavioral tests for human-facing polish across skills, /status, TUI snapshot, and /guide compass."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus import status_reader as sr
from fractalpus.capability_discovery import estimate_tokens, render_capability_compass
from fractalpus.mission_control.tui import (
    _sanitize_plain_english,
    render_plain_snapshot,
)

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = WORKTREE_ROOT / "skills"
SLASH_SYNTAX_GATE = WORKTREE_ROOT / "scripts" / "slash_command_syntax_gate.py"

POLISHED_SKILLS: tuple[str, ...] = (
    "guide",
    "status",
    "brainstorm",
    "mega-plan",
    "megaswarm",
    "ship",
    "ambitionmaxx",
    "exorcise",
    "recover-intent",
    "setup-keys",
)

_SLASH_PILL_RE = re.compile(r"\[([a-z0-9][a-z0-9_-]*)\]\(slashCommand;\1\)")
_PLAIN_ENGLISH_GUIDANCE_RE = re.compile(
    r"(?:plain[- ]english|zero[- ]jargon|jargon[- ]free|no raw internal|without jargon)",
    re.IGNORECASE,
)
_PROGRESSIVE_DISCLOSURE_RE = re.compile(
    r"(?:advanced|power[- ]user|optional|deep[- ]dive|under the hood)",
    re.IGNORECASE,
)


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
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
        key, val = line.split(":", 1)
        meta[key.strip()] = val.strip().strip('"').strip("'")
    return meta, "\n".join(lines[end_idx + 1 :])


@pytest.mark.parametrize("skill_name", POLISHED_SKILLS)
def test_polished_skill_encoding_frontmatter_pills_and_guidance(skill_name: str) -> None:
    skill_path = SKILLS_DIR / skill_name / "SKILL.md"
    assert skill_path.is_file(), f"Missing skill file: {skill_path}"

    raw = skill_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"{skill_name} must be BOM-less UTF-8"
    assert b"\r\n" not in raw and b"\r" not in raw, f"{skill_name} must use LF-only line endings"

    text = raw.decode("utf-8")
    meta, body = _parse_frontmatter(text)
    assert meta.get("name") == skill_name, f"{skill_name} frontmatter name mismatch: {meta}"
    assert meta.get("description", "").strip(), f"{skill_name} missing frontmatter description"

    # Consistent Antigravity [cmd](slashCommand;cmd) pills and zero stale [grill-me] drift
    assert _SLASH_PILL_RE.search(body), f"{skill_name} should include [cmd](slashCommand;cmd) handoff pills"
    assert "[grill-me]" not in body, f"{skill_name} contains stale [grill-me] drift"

    # Explicit plain-English / zero-jargon-leak output guidance
    assert _PLAIN_ENGLISH_GUIDANCE_RE.search(body), (
        f"{skill_name} should include explicit plain-English / zero-jargon-leak output guidance"
    )

    # Progressive disclosure: everyday default + optional advanced / power-user section
    assert _PROGRESSIVE_DISCLOSURE_RE.search(body), (
        f"{skill_name} should include progressive disclosure for optional/advanced controls"
    )


def test_polished_skills_pass_slash_command_syntax_gate() -> None:
    skill_paths = [str(SKILLS_DIR / name / "SKILL.md") for name in POLISHED_SKILLS]
    proc = subprocess.run(
        [sys.executable, "-B", str(SLASH_SYNTAX_GATE), "--paths", *skill_paths],
        cwd=str(WORKTREE_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"slash_command_syntax_gate failed:\n{proc.stdout}\n{proc.stderr}"


def test_status_reader_human_output_strips_jargon_and_preserves_contracts(tmp_path: Path) -> None:
    noisy_uuid = "12345678-1234-5678-1234-567812345678"
    view = {
        "schema_version": sr.SCHEMA_VERSION,
        "mission": {
            "title": f"Ship UX Polish cid=abc123 slot=l2_worker_1 conflict-cone S1 MAST-tagged {noisy_uuid}",
            "state": "active",
        },
        "progress": {"total": 3, "done": 2, "working": 1, "stuck": 0, "stale": 0},
        "lanes": [
            {
                "name": f"cli-lane slot=sniper_9 cid=xyz {noisy_uuid}",
                "state": "WORK",
                "summary": "Polishing S0 conflict-cone MAST-tagged output cid=999",
            }
        ],
        "blockers": [
            {
                "severity": "WARN",
                "message": f"Stale S2 cache cid=deadbeef conflict-cone {noisy_uuid}",
                "fix": "fractalpus doctor",
            }
        ],
        "cost": {"state": "unmeasured", "jev_calls": 0, "smartscript_runs": 0},
    }

    dad = sr.format_dad(view)
    summary = sr.format_summary(view)
    v3_human = sr.format_v3_status_human({"status_reader": view})

    for rendered in (dad, summary, v3_human):
        assert noisy_uuid not in rendered
        assert "cid=" not in rendered.lower()
        assert "slot=" not in rendered.lower()
        assert "conflict-cone" not in rendered.lower()
        assert "mast-tagged" not in rendered.lower()
        assert not re.search(r"\bS[0-2]\b", rendered)
        assert "Ship UX Polish" in rendered
        assert "Fix: fractalpus doctor" in rendered
        assert "[NEXT]" in rendered

    # Summary byte cap invariant (<= 2047 UTF-8 bytes)
    huge_view = dict(view)
    huge_view["blockers"] = [
        {"severity": "WARN", "message": "Long issue " + ("x" * 600), "fix": "fractalpus doctor"}
        for _ in range(10)
    ]
    huge_summary = sr.format_summary(huge_view)
    assert len(huge_summary.encode("utf-8")) <= sr.MAX_SUMMARY_BYTES

    # --json / read_status structured contract remains intact
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)
    (ops / "MISSION.json").write_text(
        json.dumps({"title": "Clean Mission", "status": "active", "schema_version": "1.0"}),
        encoding="utf-8",
    )
    (ops / "CURRENT.md").write_text("# Current\nActive.\n", encoding="utf-8")
    (ops / "fractalpus.json").write_text(json.dumps({"org": "test"}), encoding="utf-8")

    raw_view = sr.read_status(tmp_path)
    assert raw_view["schema_version"] == sr.SCHEMA_VERSION
    assert raw_view["mission"]["title"] == "Clean Mission"
    assert isinstance(raw_view["progress"], dict)
    assert isinstance(raw_view["cost"], dict)


def test_tui_plain_snapshot_strips_internal_jargon_and_shows_verdict_and_next_step() -> None:
    noisy_uuid = "abcdef01-2345-6789-abcd-ef0123456789"
    cleaned = _sanitize_plain_english(
        f"Working cid=abc slot=l1_main conflict-cone MAST-tagged S2 {noisy_uuid} cleanly"
    )
    assert noisy_uuid not in cleaned
    assert "cid=" not in cleaned.lower()
    assert "slot=" not in cleaned.lower()
    assert "conflict-cone" not in cleaned.lower()
    assert "mast-tagged" not in cleaned.lower()
    assert not re.search(r"\bS[0-2]\b", cleaned)
    assert "Working" in cleaned and "cleanly" in cleaned

    snap = render_plain_snapshot(
        {
            "generated_utc": "2026-12-31T02:00:00Z",
            "backlog_runway": {"summary": f"3 ready tasks cid=123 slot=l2_a {noisy_uuid}"},
            "active_waves": {"summary": "1 active wave (conflict-cone MAST-tagged S1)"},
            "release_train": {"summary": "Ready to ship"},
            "autopilot_health": {"summary": "Healthy and running"},
            "cost_savings_roi": {"summary": "$0.00 local checks"},
        },
        use_color=False,
    )
    assert "Health Verdict" in snap
    assert "Next Step" in snap
    assert noisy_uuid not in snap
    assert "cid=" not in snap.lower()
    assert "slot=" not in snap.lower()
    assert "conflict-cone" not in snap.lower()
    assert "mast-tagged" not in snap.lower()
    assert not re.search(r"\bS[0-2]\b", snap)


def test_capability_compass_plain_english_pills_and_token_budget(tmp_path: Path) -> None:
    tmp_plugin = tmp_path / "plugin"
    tmp_repo = tmp_path / "repo"
    (tmp_plugin / "skills" / "guide").mkdir(parents=True)
    (tmp_plugin / "skills" / "guide" / "SKILL.md").write_text(
        "---\nname: guide\ndescription: Interactive guide.\n---\nBody\n",
        encoding="utf-8",
    )
    (tmp_repo / ".ops").mkdir(parents=True)

    out = render_capability_compass(tmp_repo, plugin_root=tmp_plugin, max_tokens=240)
    assert "[CAPABILITY COMPASS]" in out
    assert "[guide](slashCommand;guide)" in out
    assert _SLASH_PILL_RE.search(out)
    assert not re.search(r"(?<![A-Za-z0-9;])/(?:guide|status|megaswarm|brainstorm)\b", out)
    assert "cid=" not in out.lower()
    assert "slot=" not in out.lower()
    assert estimate_tokens(out) < 250


@pytest.mark.parametrize("eol", ["\n", "\r\n", "\r"])
def test_skill_frontmatter_parsers_normalize_line_endings(eol: str) -> None:
    from fractalpus.quality.skill_lint_remediator import remediate_skill_content
    from fractalpus.skills_mesh.graph_validator import (
        _parse_frontmatter as gv_parse_frontmatter,
    )
    from fractalpus.skills_mesh.handoff_auditor import (
        _parse_skill_frontmatter as ha_parse_skill_frontmatter,
    )

    sample = eol.join(
        [
            "---",
            "name: sample-skill",
            "description: Handle CRLF and LF frontmatter cleanly. (Fractalpus)",
            "disable-slash-command: true",
            "---",
            "",
            "# Sample",
            "",
        ]
    )

    hidden, desc, fm_name = gv_parse_frontmatter(sample)
    assert hidden is True
    assert fm_name == "sample-skill"
    assert desc == "Handle CRLF and LF frontmatter cleanly. (Fractalpus)"

    fm = ha_parse_skill_frontmatter(sample)
    assert fm.present is True
    assert fm.disable_slash_command is True
    assert fm.name == "sample-skill"
    assert fm.description == "Handle CRLF and LF frontmatter cleanly. (Fractalpus)"

    updated, changes = remediate_skill_content(sample, path="sample/SKILL.md")
    assert updated == sample
    assert changes == []


@pytest.mark.parametrize("skill_name", ["pp", "pcp"])
def test_pp_and_pcp_skills_use_lf_line_endings(skill_name: str) -> None:
    skill_path = SKILLS_DIR / skill_name / "SKILL.md"
    raw = skill_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"{skill_name} must be BOM-less UTF-8"
    assert b"\r\n" not in raw and b"\r" not in raw, f"{skill_name} must use LF-only line endings"

