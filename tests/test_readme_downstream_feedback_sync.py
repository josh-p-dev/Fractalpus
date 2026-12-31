"""Behavioral checks for README.md living-docs sync and downstream feedback contract."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
README_PATH = REPO_ROOT / "README.md"
MANIFEST_PATH = REPO_ROOT / "docs" / "LIVING_DOCS_MANIFEST.json"
SYNC_SCRIPT_PATH = REPO_ROOT / "scripts" / "sync_living_docs.py"

VERBATIM_CONSENT_PHRASE = "I consent to public submission of this feedback."


def _read_readme() -> str:
    return README_PATH.read_text(encoding="utf-8")


def _extract_section(markdown: str, heading: str) -> str:
    pattern = re.compile(
        rf"(?ms)^##\s+{re.escape(heading)}\s*$(.*?)(?=^##\s+|\Z)"
    )
    match = pattern.search(markdown)
    assert match is not None, f"Missing '## {heading}' section in README.md"
    return match.group(1)


def test_readme_has_zero_stale_cul_command_references() -> None:
    content = _read_readme()
    matches = re.findall(r"(?i)(?:^|[\s`(/])\/cul\b", content)
    assert matches == [], f"Found stale /cul command references in README.md: {matches}"


def test_readme_documents_ghost_hands_hybrid_read_hardware_write_and_truth_invariants() -> None:
    content = _read_readme()
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))

    assert "/ghost-hands" in content
    ghost_section = _extract_section(content, "Ghost Hands")
    lower_ghost = ghost_section.lower()

    assert "hybrid read / hardware write" in lower_ghost
    assert "uia" in lower_ghost and "ax" in lower_ghost
    assert "wgc" in lower_ghost and "dxgi" in lower_ghost
    assert "jev-1.16.0" in lower_ghost and "hosted" in lower_ghost
    assert "hardware-level" in lower_ghost and "mouse" in lower_ghost and "keyboard" in lower_ghost
    assert "tier b" in lower_ghost and "confirmation" in lower_ghost

    for rule in manifest["truth_invariants"]["forbidden_phrases"]:
        hit = re.search(rule["pattern"], content)
        assert hit is None, (
            f"README.md violated truth invariant {rule['id']!r} "
            f"({rule['reason']}): matched {hit.group(0)!r}"
        )


def test_readme_documents_four_system_architecture_and_key_capabilities() -> None:
    content = _read_readme()
    lower = content.lower()

    assert "4-system architecture" in lower
    assert "pure-blood" in lower and "fractalpus-native" in lower
    assert "jev-1.16.0" in lower and "hosted" in lower
    assert "deepseek v4.1-1214" in lower
    assert "antigravity" in lower and "codex" in lower and "swarm" in lower

    assert "smartscripts v2" in lower
    assert "emergent adaptive" in lower and "skills" in lower
    assert "/podcast" in content


def test_readme_includes_downstream_feedback_section_and_prompt_block() -> None:
    content = _read_readme()

    assert 'href="#share-downstream-feedback"' in content
    feedback_section = _extract_section(content, "Share Downstream Feedback")

    assert "[fractalpus-feedback](slashCommand;fractalpus-feedback)" in feedback_section
    assert "[submit-feedback](slashCommand;submit-feedback)" in feedback_section
    assert VERBATIM_CONSENT_PHRASE in feedback_section
    assert ".ops/feedback/" in feedback_section
    assert "GitHub Discussions" in feedback_section
    assert "Issue fallback" in feedback_section

    prompt_blocks = re.findall(r"```text\r?\n(.*?)\r?\n```", feedback_section, flags=re.DOTALL)
    assert prompt_blocks, "Expected a copy-pasteable ```text ... ``` Downstream L0 Prompt Block"

    prompt_text = prompt_blocks[0]
    assert "[fractalpus-feedback](slashCommand;fractalpus-feedback)" in prompt_text
    assert "[submit-feedback](slashCommand;submit-feedback)" in prompt_text
    assert ".ops/feedback/" in prompt_text
    assert VERBATIM_CONSENT_PHRASE in prompt_text


def test_readme_preserves_autogen_live_metrics_markers() -> None:
    content = _read_readme()
    start_marker = "<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:START -->"
    end_marker = "<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:END -->"

    start_idx = content.find(start_marker)
    end_idx = content.find(end_marker)
    assert start_idx != -1, f"Missing {start_marker} in README.md"
    assert end_idx != -1, f"Missing {end_marker} in README.md"
    assert start_idx < end_idx, "README_LIVE_METRICS markers are out of order"


def test_sync_living_docs_check_readme_has_zero_mismatches() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", str(SYNC_SCRIPT_PATH), "--check", "--json", "--offline"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.stdout.strip(), f"Expected JSON output from sync_living_docs.py (stderr={proc.stderr!r})"
    payload = json.loads(proc.stdout)
    assert "README.md" in payload.get("docs_checked", [])
    readme_mismatches = [
        item for item in payload.get("mismatches", []) if item.get("file") == "README.md"
    ]
    assert readme_mismatches == [], (
        f"README.md has living-docs drift according to sync_living_docs.py: {readme_mismatches}"
    )
