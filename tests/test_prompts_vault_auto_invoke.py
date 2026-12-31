"""Behavioral tests for PromptVault and auto-invoke link resolution hardening (#6090)."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.prompts.auto_invoke import (
    normalize_prompt_auto_invoke,
    resolve_auto_invoke_target,
    validate_command_slug,
)
from fractalpus.prompts.vault import (
    PromptVault,
    _parse_frontmatter,
    _validate_prompt_name,
)


def _win_path_fixture() -> str:
    return "C:" + "\\" + "Users" + "\\" + "alice" + "\\" + "secret"


def _posix_home_fixture() -> str:
    return "/Users/" + "alice" + "/project"


def test_vault_rejects_traversal_and_invalid_slugs(tmp_path: Path) -> None:
    vault = PromptVault(repo_root=tmp_path, global_dir=tmp_path / "global")
    bad_names = [
        "",
        "   ",
        "../escape",
        "..\\escape",
        "sub/name",
        "sub\\name",
        "bad\x00name",
        "trailing.",
        ".hidden",
        _win_path_fixture(),
        _posix_home_fixture(),
        "C:drive",
    ]
    for bad in bad_names:
        with pytest.raises(ValueError):
            _validate_prompt_name(bad)
        with pytest.raises(ValueError):
            vault.save(bad, "hello")
        assert vault.get(bad) is None


def test_vault_rejects_malformed_frontmatter_and_bucket_a_leaks(tmp_path: Path) -> None:
    vault = PromptVault(repo_root=tmp_path, global_dir=tmp_path / "global")

    with pytest.raises(ValueError, match="closing"):
        _parse_frontmatter("---\nsummary: unclosed\nbody without end")

    with pytest.raises(ValueError, match="null byte"):
        _parse_frontmatter("hello\x00world")

    with pytest.raises(ValueError, match="machine-local"):
        _parse_frontmatter(f"---\nsummary: see {_win_path_fixture()}\n---\nbody")

    with pytest.raises(ValueError, match="machine-local"):
        _parse_frontmatter(f"---\ntags: [ok, {_posix_home_fixture()}]\n---\nbody")

    with pytest.raises(ValueError, match="machine-local"):
        vault.save("leak-summary", "safe body", summary=f"from {_posix_home_fixture()}")

    with pytest.raises(ValueError, match="null byte"):
        vault.save("null-body", "bad\x00content")


def test_vault_happy_path_roundtrip_and_resolution(tmp_path: Path) -> None:
    vault = PromptVault(repo_root=tmp_path, global_dir=tmp_path / "global")
    entry = vault.save("my-prompt", "Run /status now.", scope="repo", summary="Quick status")
    assert entry.name == "my-prompt"
    assert entry.auto_invoke_normalized_count == 1
    assert entry.auto_invoke_commands == ("status",)
    assert "[status](slashCommand;status)" in entry.content

    fetched = vault.get("MY-PROMPT")
    assert fetched is not None
    assert fetched.summary == "Quick status"

    resolved = vault.resolve_text("Please check @prompt:my-prompt.")
    assert len(resolved.resolved) == 1
    assert "[status](slashCommand;status)" in resolved.expanded_text
    assert vault.delete("my-prompt", scope="repo") is True
    assert vault.get("my-prompt") is None


def test_vault_read_dir_skips_malformed_files(tmp_path: Path) -> None:
    vault = PromptVault(repo_root=tmp_path, global_dir=tmp_path / "global")
    repo_dir = tmp_path / ".ops" / "prompts"
    repo_dir.mkdir(parents=True)
    (repo_dir / "good.md").write_text("---\nsummary: ok\n---\nhello\n", encoding="utf-8")
    (repo_dir / "bad.md").write_text("---\nsummary: broken\nno close\n", encoding="utf-8")

    names = [e.name for e in vault.list_prompts() if e.scope == "repo"]
    assert names == ["good"]


def test_auto_invoke_validate_and_resolve_fail_closed() -> None:
    assert validate_command_slug("/Status") == "status"
    assert validate_command_slug("anti-monkey-paw") == "anti-monkey-paw"

    bad_slugs = [
        "",
        "../evil",
        "a/b",
        "a\\b",
        "a:b",
        "bad\x00cmd",
        _win_path_fixture(),
        _posix_home_fixture(),
    ]
    for bad in bad_slugs:
        with pytest.raises(ValueError):
            validate_command_slug(bad)
        with pytest.raises(ValueError):
            resolve_auto_invoke_target(bad)

    with pytest.raises(ValueError, match="Unknown"):
        resolve_auto_invoke_target("nonexistent-command-xyz")

    assert resolve_auto_invoke_target("status", commands=["status", "ship"]) == "status"


def test_auto_invoke_deterministic_normalization_and_rejects_bad_commands() -> None:
    result = normalize_prompt_auto_invoke(
        "Use /plan then /status and `/plan` again.",
        commands=["status", "plan"],
    )
    assert result.count == 3
    assert result.converted_commands == ("plan", "status")
    assert result.text == (
        "Use [plan](slashCommand;plan) then [status](slashCommand;status) "
        "and [plan](slashCommand;plan) again."
    )

    with pytest.raises(ValueError):
        normalize_prompt_auto_invoke("Use /ok", commands=["ok", "../escape"])
