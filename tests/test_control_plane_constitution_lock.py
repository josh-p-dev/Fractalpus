"""Behavioral tests for #4747: Permanent Anti-Hollowing Control-Plane Constitution Lock."""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(REPO_ROOT), str(REPO_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pcp_engine

_UNRESOLVED_PLACEHOLDER_RE = re.compile(r"\{\{[^{}]+\}\}")
_MARKDOWN_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")

_CONTROL_PLANE_LAW_PATTERNS: list[tuple[str, str]] = [
    (
        "multi-hundred-agent HDESK/Virtual Desktops + 14.2us yield",
        (
            r"(?is)(hdesk|virtual\s+desktop).{0,240}(14\.2\s*(?:us|µs|μs|microsec)|yield)"
            r"|(14\.2\s*(?:us|µs|μs|microsec)).{0,240}(hdesk|virtual\s+desktop|yield)"
        ),
    ),
    (
        "<10ms ghost-handsd IPC / zero overfitting",
        (
            r"(?is)(<\s*10\s*ms|sub-?10\s*ms).{0,200}ghost-handsd"
            r"|ghost-handsd.{0,200}(<\s*10\s*ms|sub-?10\s*ms|ipc|overfit)"
        ),
    ),
    (
        "Shared World-State Fabric / superlinear network effect",
        (
            r"(?is)shared\s+world[- ]state(\s+(fabric|freshness))?"
            r"|superlinear.{0,120}network\s+effect"
        ),
    ),
    (
        "Anti-Hollowing real visual/audio proof gate",
        r"(?is)anti[- ]hollowing.{0,240}(visual|audio|proof|gate)",
    ),
    (
        "zero invented caps / OS headroom",
        (
            r"(?is)(no|zero)\s+invented\s+caps.{0,240}(headroom|ram|cpu|os)"
            r"|os\s+headroom"
        ),
    ),
    (
        "Always-2-Epics-Ahead track-laying",
        r"(?is)always[- ]2[- ]epics[- ]ahead|2[- ]epics[- ]ahead.{0,120}track[- ]?lay",
    ),
    (
        "Implicit Standing Local-Tool & Execution Authority",
        (
            r"(?is)implicit\s+standing.{0,120}(local[- ]tool|execution|authority)"
            r"|standing\s+local[- ]tool.{0,120}authority"
        ),
    ),
    (
        "Blood-First S0 & smartscript.v2",
        r"(?is)blood[- ]first.{0,160}smartscript\.v2|smartscript\.v2.{0,160}blood",
    ),
]

_GHOST_HANDS_SECTIONS: list[tuple[str, str]] = [
    ("Universal Multi-Agent OS Control Plane", r"(?is)universal\s+multi[- ]agent\s+os\s+control\s+plane"),
    ("Shared World-State Fabric", r"(?is)shared\s+world[- ]state\s+fabric"),
    ("Parallel Private Chrome Asset Engine", r"(?is)parallel\s+private\s+chrome\s+asset\s+engine"),
    ("Universal Studio Pipeline", r"(?is)universal\s+studio\s+pipeline"),
    ("8 Founder Non-Negotiable Control-Plane Laws", r"(?is)8\s+founder\s+non[- ]negotiable\s+control[- ]plane\s+laws"),
]


def _render_base_pcp(level: str = "L2", role: str = "builder") -> dict[str, object]:
    return pcp_engine.render_pcp(
        card={
            "level": level,
            "role": role,
            "slot": f"constitution-lock-{level.lower()}",
            "parent_cid": "parent-000",
            "brief": "Verify control-plane constitution invariants.",
        },
        plugin_root=REPO_ROOT,
        workspace_root=REPO_ROOT,
    )


def _extract_relative_markdown_links(markdown_text: str) -> list[str]:
    links: list[str] = []
    for raw in _MARKDOWN_LINK_RE.findall(markdown_text):
        target = raw.strip().split()[0].strip("<>")
        if not target or target.startswith(("#", "http://", "https://", "mailto:")):
            continue
        path_only = target.split("#", 1)[0].split("?", 1)[0]
        if path_only:
            links.append(path_only)
    return links


def test_rendered_pcp_base_has_no_unresolved_placeholders() -> None:
    rendered = _render_base_pcp()
    txt = str(rendered["text"])
    assert rendered["truncated"] is False, "Rendered PCP unexpectedly truncated"
    assert int(rendered["chars"]) < pcp_engine.MAX_PCP_CHARS, (
        f"Rendered PCP {rendered['chars']} >= MAX_PCP_CHARS ({pcp_engine.MAX_PCP_CHARS})"
    )
    unresolved = _UNRESOLVED_PLACEHOLDER_RE.findall(txt)
    assert not unresolved, f"Unresolved template placeholders in rendered PCP: {unresolved}"


@pytest.mark.parametrize(("law_name", "pattern"), _CONTROL_PLANE_LAW_PATTERNS)
def test_rendered_pcp_base_encodes_control_plane_law(law_name: str, pattern: str) -> None:
    txt = str(_render_base_pcp()["text"])
    assert re.search(pattern, txt), (
        f"Rendered pcp/base.md is missing semantic invariant for: {law_name}"
    )


@pytest.mark.parametrize(("section_name", "pattern"), _GHOST_HANDS_SECTIONS)
def test_ghost_hands_doc_documents_required_architecture_section(
    section_name: str,
    pattern: str,
) -> None:
    doc_path = REPO_ROOT / "docs" / "GHOST-HANDS.md"
    assert doc_path.is_file(), f"Missing doc: {doc_path}"
    text = doc_path.read_text(encoding="utf-8")
    assert re.search(pattern, text), (
        f"docs/GHOST-HANDS.md is missing required section: {section_name}"
    )


def test_ghost_hands_doc_relative_markdown_links_exist() -> None:
    doc_path = REPO_ROOT / "docs" / "GHOST-HANDS.md"
    assert doc_path.is_file(), f"Missing doc: {doc_path}"
    text = doc_path.read_text(encoding="utf-8")
    links = _extract_relative_markdown_links(text)
    assert links, "Expected at least one relative markdown link in docs/GHOST-HANDS.md"

    docs_dir = doc_path.parent
    missing = [rel for rel in links if not (docs_dir / rel).resolve().exists()]
    assert not missing, f"Broken relative links in docs/GHOST-HANDS.md: {missing}"
