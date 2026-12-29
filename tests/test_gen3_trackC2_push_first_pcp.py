"""Behavioral tests for Track C-2 (#4090): Push-first built-in send_message in L2 & L3 PCP contracts."""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(REPO_ROOT), str(REPO_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pcp_engine  # noqa: E402

_UNRENDERED_PLACEHOLDER_RE = re.compile(r"\{\{[A-Z0-9_]+\}\}")


@pytest.mark.parametrize("level", ["l2", "l3"])
def test_rendered_l2_l3_pcp_mandates_push_first_send_message_and_forbids_file_inbox_primary(level: str) -> None:
    rendered = pcp_engine.render_pcp(
        card={
            "level": level.upper(),
            "role": "builder",
            "slot": f"trackC2-{level}",
            "parent_cid": "parent-000",
            "brief": "Execute lane.",
        },
        plugin_root=REPO_ROOT,
        workspace_root=REPO_ROOT,
    )
    txt = rendered["text"]
    assert rendered["truncated"] is False, f"{level} PCP truncated"
    assert rendered["chars"] < 8192, (
        f"{level} PCP {rendered['chars']} >= 8192"
    )
    assert rendered["chars"] < pcp_engine.MAX_PCP_CHARS, (
        f"{level} PCP {rendered['chars']} >= MAX_PCP_CHARS ({pcp_engine.MAX_PCP_CHARS})"
    )
    assert not _UNRENDERED_PLACEHOLDER_RE.search(txt), (
        f"{level} PCP has unrendered placeholder(s): {_UNRENDERED_PLACEHOLDER_RE.findall(txt)}"
    )
    assert "send_message(Recipient=parent_cid, Message=...)" in txt
    assert "FIRST" in txt
    assert "completion/error/blocker" in txt
    assert "fractalpus bus send --file-inbox" in txt
    assert "fallback-only" in txt.lower()


def test_l3_cheat_card_carries_push_first_send_message_mandate() -> None:
    rendered = pcp_engine.render_pcp(
        card={
            "level": "L3",
            "role": "builder",
            "slot": "trackC2-l3-cheat",
            "parent_cid": "parent-000",
            "brief": "Execute lane.",
        },
        plugin_root=REPO_ROOT,
        workspace_root=REPO_ROOT,
    )
    txt = rendered["text"]
    marker = "L3 Instinct Cheat Card"
    assert marker in txt
    cheat_card = txt[txt.index(marker) :]
    assert "Push-First" in cheat_card
    assert "send_message(Recipient=parent_cid, Message=...)" in cheat_card
    assert "--file-inbox" in cheat_card
    assert "fallback-only" in cheat_card.lower()


def test_all_l2_l3_role_combos_stay_under_max_pcp_chars_without_leftover_placeholders() -> None:
    for level in ("l2", "l3"):
        for role in pcp_engine.VALID_ROLES:
            rendered = pcp_engine.render_pcp(
                card={
                    "level": level.upper(),
                    "role": role,
                    "slot": f"c2-{level}-{role}",
                    "parent_cid": "parent-000",
                    "brief": "Execute lane.",
                },
                plugin_root=REPO_ROOT,
                workspace_root=REPO_ROOT,
            )
            assert rendered["truncated"] is False, f"{level}+{role} truncated"
            assert rendered["chars"] < 8192, (
                f"{level}+{role}: {rendered['chars']} >= 8192"
            )
            assert rendered["chars"] < pcp_engine.MAX_PCP_CHARS, (
                f"{level}+{role}: {rendered['chars']} >= {pcp_engine.MAX_PCP_CHARS}"
            )
            assert not _UNRENDERED_PLACEHOLDER_RE.search(rendered["text"]), (
                f"{level}+{role} unrendered placeholders: {_UNRENDERED_PLACEHOLDER_RE.findall(rendered['text'])}"
            )
