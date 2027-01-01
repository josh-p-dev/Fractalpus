"""Behavioral tests for Prompt Vault durability verifier (AF-2 #7959)."""

from __future__ import annotations

from pathlib import Path

from fractalpus.prompts.auto_invoke import normalize_and_verify_prompt_durability
from fractalpus.prompts.vault_durability_verifier import (
    UTF8_BOM,
    check_auto_invoke_links,
    check_line_ending_hygiene,
    verify_prompt_durability,
    verify_vault_file,
)


def test_clean_bomless_lf_prompt_passes() -> None:
    payload = b"Run [plan](slashCommand;plan) and keep invariants green.\n"
    receipt = verify_prompt_durability("ship_check", payload, commands=("plan",))
    data = receipt.to_dict()

    assert receipt.ok is True
    assert receipt.utf8_valid is True
    assert receipt.has_bom is False
    assert receipt.has_crlf is False
    assert receipt.has_lone_cr is False
    assert receipt.auto_invoke_normalized is True
    assert receipt.canonical_links == ("[plan](slashCommand;plan)",)
    assert receipt.stale_commands == ()
    assert receipt.anchor_resolved is True
    assert receipt.roundtrip_stable is True
    assert len(receipt.sha256) == 64
    assert receipt.errors == ()
    assert data["ok"] is True
    assert data["prompt_name"] == "ship_check"


def test_detects_utf8_bom_crlf_and_lone_cr() -> None:
    bom_bytes = UTF8_BOM + b"hello\n"
    bom_receipt = verify_prompt_durability("bom_prompt", bom_bytes, commands=("plan",))
    assert bom_receipt.ok is False
    assert bom_receipt.has_bom is True
    assert any("BOM" in err for err in bom_receipt.errors)

    crlf_receipt = verify_prompt_durability("crlf_prompt", b"a\r\nb\r\n", commands=("plan",))
    assert crlf_receipt.ok is False
    assert crlf_receipt.has_crlf is True
    assert crlf_receipt.has_lone_cr is False

    cr_receipt = verify_prompt_durability("cr_prompt", b"a\rb\n", commands=("plan",))
    assert cr_receipt.ok is False
    assert cr_receipt.has_lone_cr is True


def test_detects_invalid_utf8_bytes() -> None:
    utf8_valid, has_bom, has_crlf, has_lone_cr, decoded = check_line_ending_hygiene(
        b"\xff\xfe\x00"
    )
    assert utf8_valid is False
    assert has_bom is False
    assert has_crlf is False
    assert has_lone_cr is False
    assert decoded == ""

    receipt = verify_prompt_durability("bad_utf8", b"\xff\xfe", commands=("plan",))
    assert receipt.ok is False
    assert receipt.utf8_valid is False
    assert any("UTF-8" in err for err in receipt.errors)


def test_detects_unnormalized_slash_command_and_ignores_fenced_blocks() -> None:
    is_norm, links, stale = check_auto_invoke_links(
        "Use /plan before coding.\n", commands=("plan",)
    )
    assert is_norm is False
    assert links == ()
    assert stale == ("plan",)

    fenced = "```bash\n/plan\n```\n"
    fenced_ok, _, fenced_stale = check_auto_invoke_links(fenced, commands=("plan",))
    assert fenced_ok is True
    assert fenced_stale == ()


def test_verify_vault_file_and_roundtrip_dir(tmp_path: Path) -> None:
    vault_file = tmp_path / "daily_brief.md"
    vault_file.write_bytes(b"Summary with [status](slashCommand;status).\n")

    receipt = verify_vault_file(vault_file, commands=("status",))
    assert receipt.ok is True
    assert receipt.prompt_name == "daily_brief"
    assert receipt.anchor_resolved is True
    assert receipt.roundtrip_stable is True

    roundtrip_dir = tmp_path / "roundtrip"
    rt_receipt = verify_prompt_durability(
        "daily_brief",
        vault_file.read_bytes(),
        vault_dir=roundtrip_dir,
        commands=("status",),
    )
    assert rt_receipt.ok is True
    assert (roundtrip_dir / "daily_brief.md").read_bytes() == vault_file.read_bytes()


def test_normalize_and_verify_prompt_durability_wiring(tmp_path: Path) -> None:
    result, receipt = normalize_and_verify_prompt_durability(
        "plan_runner",
        "Always run /plan first.\n",
        commands=("plan",),
        vault_dir=tmp_path,
    )
    assert result.count == 1
    assert result.text == "Always run [plan](slashCommand;plan) first.\n"
    assert receipt.ok is True
    assert receipt.auto_invoke_normalized is True
    assert receipt.canonical_links == ("[plan](slashCommand;plan)",)
    assert (tmp_path / "plan_runner.md").read_text(encoding="utf-8") == result.text
