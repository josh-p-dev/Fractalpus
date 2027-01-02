"""Tests for BH-9B (#9528): fast atomic skills & command registry index cache."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import help_cmd, skill_config_cmd
from fractalpus.commands.registry_index_cache import (
    CACHE_SCHEMA_VERSION,
    compute_registry_fingerprint,
    default_cache_path,
    get_or_build_commands_index,
    get_or_build_skills_index,
    load_registry_index,
    save_registry_index,
)


def _write_skill(skills_dir: Path, slug: str, *, description: str, body: str = "", aliases: list[str] | None = None) -> Path:
    skill_dir = skills_dir / slug
    skill_dir.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"name: {slug}", f"description: {description}"]
    if aliases:
        lines.append(f"aliases: [{', '.join(aliases)}]")
    lines.extend(["---", body or f"Use fractalpus help to inspect {slug}."])
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return skill_md


def _write_cmd(commands_dir: Path, filename: str, content: str) -> Path:
    commands_dir.mkdir(parents=True, exist_ok=True)
    cmd_path = commands_dir / filename
    cmd_path.write_text(content, encoding="utf-8")
    return cmd_path


def test_warm_cache_hit_skips_frontmatter_and_glob(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    skills_dir = tmp_path / "skills"
    cache_path = tmp_path / ".ops" / "cache" / "registry_index.json"
    _write_skill(skills_dir, "alpha", description="Alpha helper skill", aliases=["alp"])
    _write_skill(skills_dir, "beta", description="Beta diagnostic skill", body="Run fractalpus upgrade.")

    alias_map = {"help": "help", "upgrade": "upgrade"}
    uncached = help_cmd._scan_skills(skills_dir, alias_map)
    first = help_cmd._discover_skills(alias_map, skills_dir=skills_dir, cache_path=cache_path)
    assert first == uncached
    assert cache_path.is_file()

    read_calls = 0
    orig_read_text = Path.read_text

    def _counting_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal read_calls
        if skills_dir in self.parents and self.name == "SKILL.md":
            read_calls += 1
        return orig_read_text(self, *args, **kwargs)

    glob_calls = 0
    orig_glob = Path.glob

    def _counting_glob(self: Path, pattern: str):
        nonlocal glob_calls
        if self == skills_dir:
            glob_calls += 1
        return orig_glob(self, pattern)

    monkeypatch.setattr(Path, "read_text", _counting_read_text)
    monkeypatch.setattr(Path, "glob", _counting_glob)

    second = help_cmd._discover_skills(alias_map, skills_dir=skills_dir, cache_path=cache_path)
    assert second == uncached
    assert read_calls == 0
    assert glob_calls == 0


def test_skill_edit_add_delete_invalidate_via_fingerprint(tmp_path: Path) -> None:
    skills_dir = tmp_path / "skills"
    cache_path = tmp_path / ".ops" / "cache" / "registry_index.json"
    alpha_md = _write_skill(skills_dir, "alpha", description="Alpha v1 desc")
    alias_map = {"help": "help", "upgrade": "upgrade"}

    initial = help_cmd._discover_skills(alias_map, skills_dir=skills_dir, cache_path=cache_path)
    assert [s["name"] for s in initial] == ["alpha"]
    assert initial[0]["description"] == "Alpha v1 desc"

    # Same-size, same-mtime edit must still invalidate via SHA-384 content fingerprint.
    orig_stat = alpha_md.stat()
    alpha_md.write_text(alpha_md.read_text(encoding="utf-8").replace("Alpha v1 desc", "Alpha v2 desc"), encoding="utf-8")
    os.utime(alpha_md, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))

    edited = help_cmd._discover_skills(alias_map, skills_dir=skills_dir, cache_path=cache_path)
    assert edited[0]["description"] == "Alpha v2 desc"

    # Add a new skill.
    gamma_dir = _write_skill(skills_dir, "gamma", description="Gamma added skill").parent
    added = help_cmd._discover_skills(alias_map, skills_dir=skills_dir, cache_path=cache_path)
    assert [s["name"] for s in added] == ["alpha", "gamma"]

    # Delete the added skill.
    (gamma_dir / "SKILL.md").unlink()
    gamma_dir.rmdir()
    deleted = help_cmd._discover_skills(alias_map, skills_dir=skills_dir, cache_path=cache_path)
    assert [s["name"] for s in deleted] == ["alpha"]


def test_command_cell_edit_add_delete_invalidate(tmp_path: Path) -> None:
    commands_dir = tmp_path / "commands"
    cache_path = tmp_path / ".ops" / "cache" / "registry_index.json"
    one_cmd = _write_cmd(commands_dir, "one_cmd.py", "NAME = 'one'\n")
    _write_cmd(commands_dir, "_ignored_helper.py", "HELPER = True\n")

    build_calls = 0

    def _builder() -> list[dict[str, Any]]:
        nonlocal build_calls
        build_calls += 1
        return [
            {"name": p.stem.removesuffix("_cmd"), "file": p.name}
            for p in sorted(commands_dir.iterdir())
            if not p.name.startswith("_") and p.name.endswith("_cmd.py")
        ]

    first = get_or_build_commands_index(commands_dir, _builder, cache_path=cache_path)
    assert first == [{"name": "one", "file": "one_cmd.py"}]
    assert build_calls == 1

    # Warm hit must not rebuild.
    second = get_or_build_commands_index(commands_dir, _builder, cache_path=cache_path)
    assert second == first
    assert build_calls == 1

    # Modify existing command cell.
    one_cmd.write_text("NAME = 'one-updated'\n", encoding="utf-8")
    third = get_or_build_commands_index(commands_dir, _builder, cache_path=cache_path)
    assert third == first
    assert build_calls == 2

    # Add a command cell.
    two_cmd = _write_cmd(commands_dir, "two_cmd.py", "NAME = 'two'\n")
    fourth = get_or_build_commands_index(commands_dir, _builder, cache_path=cache_path)
    assert [c["name"] for c in fourth] == ["one", "two"]
    assert build_calls == 3

    # Delete a command cell.
    two_cmd.unlink()
    fifth = get_or_build_commands_index(commands_dir, _builder, cache_path=cache_path)
    assert [c["name"] for c in fifth] == ["one"]
    assert build_calls == 4


def test_search_help_parity_between_uncached_and_cached(tmp_path: Path) -> None:
    skills_dir = tmp_path / "skills"
    cache_path = tmp_path / ".ops" / "cache" / "registry_index.json"
    _write_skill(skills_dir, "delta", description="Delta upgrade helper", body="Use fractalpus upgrade.", aliases=["dlt"])

    cmds, alias_map = help_cmd._discover_commands_and_aliases(cache_path=cache_path)
    expected_skills = help_cmd._scan_skills(skills_dir, alias_map)

    result_cold = help_cmd.search_help("delta", skills_dir=skills_dir, cache_path=cache_path)
    result_warm = help_cmd.search_help("delta", skills_dir=skills_dir, cache_path=cache_path)

    assert result_cold == result_warm
    assert result_warm["skills"] == expected_skills
    assert "upgrade" in result_warm["resolved_commands"]
    assert len(cmds) > 0


def test_bom_free_utf8_and_corrupt_schema_recovery(tmp_path: Path) -> None:
    skills_dir = tmp_path / "skills"
    cache_path = tmp_path / ".ops" / "cache" / "registry_index.json"
    _write_skill(skills_dir, "epsilon", description="Epsilon test skill")

    entries = get_or_build_skills_index(
        skills_dir,
        lambda: [{"name": "epsilon"}],
        cache_path=cache_path,
    )
    assert entries == [{"name": "epsilon"}]
    raw_bytes = cache_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")
    loaded = json.loads(raw_bytes.decode("utf-8"))
    assert loaded["schema"] == CACHE_SCHEMA_VERSION

    # Corrupt JSON triggers clean rebuild.
    cache_path.write_text("{not valid json", encoding="utf-8")
    assert load_registry_index(cache_path) is None
    rebuilt = get_or_build_skills_index(
        skills_dir,
        lambda: [{"name": "epsilon", "rebuilt": True}],
        cache_path=cache_path,
    )
    assert rebuilt == [{"name": "epsilon", "rebuilt": True}]

    # Schema mismatch triggers clean rebuild.
    save_registry_index({"schema": "old.v0", "skills": {"entries": []}}, cache_path)
    assert load_registry_index(cache_path) is None
    rebuilt_schema = get_or_build_skills_index(
        skills_dir,
        lambda: [{"name": "epsilon", "schema_ok": True}],
        cache_path=cache_path,
    )
    assert rebuilt_schema == [{"name": "epsilon", "schema_ok": True}]


def test_fail_open_on_unwritable_cache_path(tmp_path: Path) -> None:
    skills_dir = tmp_path / "skills"
    _write_skill(skills_dir, "zeta", description="Zeta skill")

    blocker_file = tmp_path / "not_a_dir"
    blocker_file.write_text("file", encoding="utf-8")
    bad_cache_path = blocker_file / "nested" / "registry_index.json"

    assert save_registry_index({"schema": CACHE_SCHEMA_VERSION}, bad_cache_path) is False
    result = get_or_build_skills_index(
        skills_dir,
        lambda: [{"name": "zeta"}],
        cache_path=bad_cache_path,
    )
    assert result == [{"name": "zeta"}]


def test_fingerprint_and_skill_config_warmup(tmp_path: Path) -> None:
    skills_dir = tmp_path / "skills"
    commands_dir = tmp_path / "commands"
    _write_skill(skills_dir, "theta", description="Theta skill")
    _write_cmd(commands_dir, "theta_cmd.py", "X = 1\n")

    fp = compute_registry_fingerprint(skills_dir, commands_dir)
    assert fp["skills_count"] == 1
    assert fp["commands_count"] == 1
    expected_digest_len = hashlib.sha384().digest_size * 2
    hex_chars = set("0123456789abcdef")
    for key in ("skills", "commands", "combined"):
        digest = fp[key]
        assert isinstance(digest, str)
        assert len(digest) == expected_digest_len
        assert set(digest) <= hex_chars
    assert fp["combined"] == hashlib.sha384(f"skills:{fp['skills']}|commands:{fp['commands']}".encode()).hexdigest()

    default_path = default_cache_path(tmp_path)
    assert default_path == tmp_path / ".ops" / "cache" / "registry_index.json"

    warmed = skill_config_cmd._warm_skills_registry_index(tmp_path)
    assert warmed == [{"name": "theta", "path": "skills/theta/SKILL.md"}]
    assert default_path.is_file()
