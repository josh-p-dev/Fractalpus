"""Behavioral and live entrypoint tests for PV-1 Prompt Vault and @prompt hook."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import fractalpus.commands as commands_registry
from fractalpus.cli import main as cli_main
from fractalpus.prompts import (
    PromptVault,
    estimate_tokens,
    format_token_estimate,
    get_builtin_preset,
    list_builtin_presets,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
DISPATCHER_PATH = REPO_ROOT / "hooks" / "pre_invocation_dispatcher.py"


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    rc = cli_main(argv)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _run_dispatcher(payload: dict[str, Any], *, cwd: Path, global_dir: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = ""
    env["FRACTALPUS_PROMPTS_GLOBAL_DIR"] = str(global_dir)
    return subprocess.run(
        [sys.executable, str(DISPATCHER_PATH)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=str(cwd),
        env=env,
        timeout=20,
        check=False,
    )


def test_builtin_presets_universal_and_case_insensitive() -> None:
    presets = list_builtin_presets()
    names = {p.name for p in presets}
    assert {"AmbitionMaxx", "AntiMonkeyPaw", "StrictVerifier"}.issubset(names)

    for expected_name in ("AmbitionMaxx", "AntiMonkeyPaw", "StrictVerifier"):
        lower = get_builtin_preset(expected_name.lower())
        upper = get_builtin_preset(expected_name.upper())
        assert lower is not None
        assert upper is not None
        assert lower.name == expected_name
        assert upper.name == expected_name
        assert lower.scope == "builtin"
        assert lower.summary.strip()
        assert len(lower.content.strip()) > 40
        assert "](slashCommand;" in lower.content

    assert get_builtin_preset("NonExistentPresetXYZ") is None


def test_prompt_vault_precedence_and_fallback(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    global_dir = tmp_path / "global_prompts"
    vault = PromptVault(repo_root=repo_root, global_dir=global_dir)

    initial = vault.get("AmbitionMaxx")
    assert initial is not None
    assert initial.scope == "builtin"

    vault.save("AmbitionMaxx", "Global override content for AmbitionMaxx.", scope="global", summary="Global")
    after_global = vault.get("ambitionmaxx")
    assert after_global is not None
    assert after_global.scope == "global"
    assert "Global override content" in after_global.content

    listed_global = {p.name.lower(): p for p in vault.list_prompts()}
    assert listed_global["ambitionmaxx"].scope == "global"

    vault.save("AmbitionMaxx", "Repo override content for AmbitionMaxx.", scope="repo", summary="Repo")
    after_repo = vault.get("AmbitionMaxx")
    assert after_repo is not None
    assert after_repo.scope == "repo"
    assert "Repo override content" in after_repo.content

    listed_repo = {p.name.lower(): p for p in vault.list_prompts()}
    assert listed_repo["ambitionmaxx"].scope == "repo"

    assert vault.delete("AmbitionMaxx", scope="repo") is True
    fallback_global = vault.get("AmbitionMaxx")
    assert fallback_global is not None
    assert fallback_global.scope == "global"

    assert vault.delete("AmbitionMaxx", scope="global") is True
    fallback_builtin = vault.get("AmbitionMaxx")
    assert fallback_builtin is not None
    assert fallback_builtin.scope == "builtin"

    with pytest.raises(ValueError):
        vault.delete("AmbitionMaxx", scope="builtin")

    with pytest.raises(ValueError):
        vault.save("../escape", "bad", scope="repo")


def test_estimate_tokens_and_format() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("   \n\t  ") == 0

    short_tokens = estimate_tokens("hello world")
    long_tokens = estimate_tokens("hello world " * 20)
    assert short_tokens > 0
    assert long_tokens > short_tokens
    assert estimate_tokens("hello world") == short_tokens

    assert format_token_estimate(short_tokens) == f"~{short_tokens} tok"
    assert format_token_estimate(0) == "~0 tok"


def test_import_folder_skip_and_overwrite(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    global_dir = tmp_path / "global_prompts"
    src_dir = tmp_path / "import_src"
    src_dir.mkdir(parents=True)

    md_file = src_dir / "AlphaRule.md"
    txt_file = src_dir / "BetaRule.txt"
    md_file.write_text("# Alpha\nAlways verify assumptions.\n", encoding="utf-8", newline="\n")
    txt_file.write_text("Beta rule plain text content.\n", encoding="utf-8", newline="\n")

    vault = PromptVault(repo_root=repo_root, global_dir=global_dir)
    first = vault.import_folder(src_dir, scope="repo", overwrite=False)
    assert first.scope == "repo"
    assert set(first.imported) == {"AlphaRule", "BetaRule"}
    assert first.skipped == []
    assert first.total_tokens > 0

    alpha = vault.get("AlphaRule")
    beta = vault.get("BetaRule")
    assert alpha is not None and "Always verify assumptions." in alpha.content
    assert beta is not None and "Beta rule plain text content." in beta.content

    md_file.write_text("# Alpha v2\nUpdated alpha content.\n", encoding="utf-8", newline="\n")
    txt_file.write_text("Updated beta content.\n", encoding="utf-8", newline="\n")

    second = vault.import_folder(src_dir, scope="repo", overwrite=False)
    assert second.imported == []
    assert set(second.skipped) == {"AlphaRule", "BetaRule"}
    alpha_after_skip = vault.get("AlphaRule")
    assert alpha_after_skip is not None and "Always verify assumptions." in alpha_after_skip.content

    third = vault.import_folder(src_dir, scope="repo", overwrite=True)
    assert set(third.imported) == {"AlphaRule", "BetaRule"}
    assert third.skipped == []
    assert third.total_tokens > 0
    alpha_after_overwrite = vault.get("AlphaRule")
    assert alpha_after_overwrite is not None and "Updated alpha content." in alpha_after_overwrite.content


def test_suggest_and_resolve_text(tmp_path: Path) -> None:
    vault = PromptVault(repo_root=tmp_path / "repo", global_dir=tmp_path / "global_prompts")

    suggestions = vault.suggest("AmbitionMxz")
    assert "AmbitionMaxx" in suggestions

    resolved = vault.resolve_text("Apply @prompt:AmbitionMaxx to this design.")
    assert len(resolved.resolved) == 1
    assert resolved.resolved[0].name == "AmbitionMaxx"
    assert resolved.missing == {}
    assert resolved.total_tokens > 0
    assert "~" in resolved.receipt and "tok" in resolved.receipt
    assert resolved.resolved[0].content.strip() in resolved.expanded_text

    typo = vault.resolve_text("Apply @prompt:AmbitionMxz to this design.")
    assert typo.resolved == ()
    assert "AmbitionMxz" in typo.missing
    assert "AmbitionMaxx" in typo.missing["AmbitionMxz"]


def test_cli_prompt_crud_import_resolve(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo_root = tmp_path / "repo"
    global_dir = tmp_path / "global_prompts"
    repo_root.mkdir(parents=True)
    common = ["--repo-root", str(repo_root), "--global-dir", str(global_dir)]

    rc, out, _ = _run_cli(["prompt", "list", "--json", *common], capsys)
    assert rc == 0
    listed = json.loads(out)
    items = listed["prompts"] if isinstance(listed, dict) and "prompts" in listed else listed
    names = {item["name"] for item in items}
    assert {"AmbitionMaxx", "AntiMonkeyPaw", "StrictVerifier"}.issubset(names)

    rc, out, _ = _run_cli(
        [
            "prompt",
            "save",
            "TeamStyle",
            "--text",
            "Prefer small focused modules with clear contracts.",
            "--summary",
            "Team style guide",
            "--scope",
            "repo",
            "--json",
            *common,
        ],
        capsys,
    )
    assert rc == 0
    saved_raw = json.loads(out)
    saved = saved_raw.get("prompt", saved_raw)
    assert saved["name"] == "TeamStyle"
    assert saved["scope"] == "repo"

    for subcmd in ("show", "get"):
        rc, out, _ = _run_cli(["prompt", subcmd, "TeamStyle", "--json", *common], capsys)
        assert rc == 0
        shown_raw = json.loads(out)
        shown = shown_raw.get("prompt", shown_raw)
        assert shown["name"] == "TeamStyle"
        assert "small focused modules" in shown["content"]

    rc, out, err = _run_cli(["prompt", "show", "AmbitionMxz", *common], capsys)
    assert rc == 1
    assert "AmbitionMaxx" in (out + err)

    import_dir = tmp_path / "cli_import"
    import_dir.mkdir()
    (import_dir / "ImportedGuide.md").write_text("Imported via CLI.\n", encoding="utf-8", newline="\n")
    rc, out, _ = _run_cli(
        ["prompt", "import", str(import_dir), "--scope", "repo", "--json", *common],
        capsys,
    )
    assert rc == 0
    imp = json.loads(out)
    assert "ImportedGuide" in imp["imported"]

    rc, out, _ = _run_cli(
        ["prompt", "resolve", "Follow @prompt:TeamStyle", "--json", *common],
        capsys,
    )
    assert rc == 0
    res = json.loads(out)
    assert res["total_tokens"] > 0
    assert "~" in res["receipt"] and "tok" in res["receipt"]

    rc, out, _ = _run_cli(
        ["prompt", "delete", "TeamStyle", "--scope", "repo", "--json", *common],
        capsys,
    )
    assert rc == 0
    rc, _, _ = _run_cli(["prompt", "show", "TeamStyle", *common], capsys)
    assert rc == 1


@pytest.mark.parametrize(
    ("scope", "conversation_id"),
    [
        ("repo", None),
        ("conversation", "conv-pv1-test-42"),
    ],
)
def test_cli_prompt_pcp_lifecycle(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    scope: str,
    conversation_id: str | None,
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True)
    scope_args = ["--scope", scope, "--repo-root", str(repo_root), "--json"]
    if conversation_id is not None:
        scope_args.extend(["--conversation-id", conversation_id])
        anchor_path = repo_root / ".ops" / "pcp_anchors" / f"{conversation_id}.json"
    else:
        anchor_path = repo_root / ".ops" / "pcp_anchor.json"

    rc, out, _ = _run_cli(
        [
            "prompt",
            "pcp",
            "arm",
            "--prompt",
            "@prompt:AmbitionMaxx",
            "--text",
            "Keep verification strict.",
            *scope_args,
        ],
        capsys,
    )
    assert rc == 0
    assert anchor_path.is_file()
    armed = json.loads(anchor_path.read_text(encoding="utf-8"))
    assert armed["schema_version"] == 1
    assert armed["scope"] == scope
    assert armed["conversation_id"] == conversation_id
    assert armed["active"] is True
    assert armed["paused"] is False
    assert armed["prompt_ref"] == "AmbitionMaxx"
    assert armed["inline_text"] == "Keep verification strict."

    rc, out, _ = _run_cli(["prompt", "pcp", "show", *scope_args], capsys)
    assert rc == 0
    shown_raw = json.loads(out)
    shown = shown_raw.get("anchor", shown_raw)
    assert shown["active"] is True
    assert shown["paused"] is False

    rc, _, _ = _run_cli(["prompt", "pcp", "pause", *scope_args], capsys)
    assert rc == 0
    paused = json.loads(anchor_path.read_text(encoding="utf-8"))
    assert paused["paused"] is True

    rc, _, _ = _run_cli(["prompt", "pcp", "resume", *scope_args], capsys)
    assert rc == 0
    resumed = json.loads(anchor_path.read_text(encoding="utf-8"))
    assert resumed["paused"] is False
    assert resumed["active"] is True

    rc, _, _ = _run_cli(["prompt", "pcp", "clear", *scope_args], capsys)
    assert rc == 0
    if anchor_path.exists():
        cleared = json.loads(anchor_path.read_text(encoding="utf-8"))
        assert cleared["active"] is False


def _extract_dispatcher_text(data: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("systemMessage", "additionalContext"):
        val = data.get(key)
        if isinstance(val, str) and val:
            parts.append(val)
    for step in data.get("injectSteps") or ():
        if isinstance(step, dict):
            sm_obj = step.get("systemMessage")
            if isinstance(sm_obj, dict):
                txt = sm_obj.get("systemMessage")
                if isinstance(txt, str) and txt:
                    parts.append(txt)
    return "\n".join(parts)


def test_pre_invocation_dispatcher_subprocess_at_prompt(tmp_path: Path) -> None:
    global_dir = tmp_path / "global_prompts"
    ambition = get_builtin_preset("AmbitionMaxx")
    assert ambition is not None
    snippet = ambition.content.strip().splitlines()[0][:30]

    # 1. Valid @prompt:AmbitionMaxx
    proc_ok = _run_dispatcher(
        {"prompt": "Please review this PR with @prompt:AmbitionMaxx"},
        cwd=tmp_path,
        global_dir=global_dir,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr
    data_ok = json.loads(proc_ok.stdout)
    combined_ok = _extract_dispatcher_text(data_ok)
    assert "[PromptVault]" in combined_ok
    assert "~" in combined_ok and "tok" in combined_ok
    assert snippet in combined_ok

    # 2. Typo @prompt:AmbitionMxz -> fuzzy suggestion
    proc_typo = _run_dispatcher(
        {"prompt": "Please review this PR with @prompt:AmbitionMxz"},
        cwd=tmp_path,
        global_dir=global_dir,
    )
    assert proc_typo.returncode == 0, proc_typo.stderr
    data_typo = json.loads(proc_typo.stdout)
    combined_typo = _extract_dispatcher_text(data_typo)
    assert "Did you mean:" in combined_typo
    assert "AmbitionMaxx" in combined_typo

    # 3. No @prompt: -> fast no-op (no [PromptVault] in output)
    proc_noop = _run_dispatcher(
        {"prompt": "Just a normal message without any prompt reference."},
        cwd=tmp_path,
        global_dir=global_dir,
    )
    assert proc_noop.returncode == 0, proc_noop.stderr
    assert "[PromptVault]" not in proc_noop.stdout


def test_commands_registry_discovers_and_registers_prompt_live_entrypoint(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    discovered = commands_registry.discover_commands()
    assert "prompt" in discovered
    spec = commands_registry.get_command_spec("prompt")
    assert spec is not None
    assert spec.name == "prompt"
    assert spec.register_parser is not None

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    registered = commands_registry.register_all_commands(subparsers)
    assert "prompt" in registered

    repo_root = tmp_path / "repo"
    global_dir = tmp_path / "global_prompts"
    repo_root.mkdir(parents=True)
    common = ["--repo-root", str(repo_root), "--global-dir", str(global_dir), "--json"]

    args_save = parser.parse_args(
        ["prompt", "save", "LiveEntryRule", "--text", "Always verify live entrypoints.", "--scope", "repo", *common]
    )
    assert args_save.func(args_save) == 0
    saved = json.loads(capsys.readouterr().out)
    assert saved["ok"] is True
    assert saved["prompt"]["name"] == "LiveEntryRule"

    args_list = parser.parse_args(["prompt", "list", *common])
    assert args_list.func(args_list) == 0
    listed = json.loads(capsys.readouterr().out)
    assert any(item["name"] == "LiveEntryRule" for item in listed)

    args_resolve = parser.parse_args(["prompt", "resolve", "Use @prompt:LiveEntryRule", *common])
    assert args_resolve.func(args_resolve) == 0
    resolved = json.loads(capsys.readouterr().out)
    assert "Always verify live entrypoints." in resolved["expanded_text"]
    assert resolved["total_tokens"] > 0
