"""Wave 7A parity tests for Fractalpus skills and unified `fractalpus` CLI docs.

Pure Python 3.10+ standard library + pytest, cross-OS, zero external deps.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = REPO_ROOT / "skills"

# Verified CLI surface (kept in sync with scripts/fractalpus_cli.py, org_bus.py, gh_board.py).
VALID_TOP_LEVEL_COMMANDS: frozenset[str] = frozenset({
    "init",
    "install",
    "status",
    "upgrade",
    "fleet",
    "models",
    "preset",
    "doctor",
    "metrics",
    "bus",
    "board",
    "crosscheck",
    "cul",
    "gear",
    "top",
    "train",
    "vitals",
    "watch",
    "peer-review",
    "capabilities",
})

VALID_BUS_SUBCOMMANDS: frozenset[str] = frozenset({
    "launch",
    "launch-one",
    "launch-sniper",
    "status",
    "watch",
    "retire",
    "rebind",
    "validate",
    "board-post",
    "board-read",
    "board-clear",
    "audit-worktrees",
    "close-wave",
    "rotate-shift",
})

VALID_BOARD_SUBCOMMANDS: frozenset[str] = frozenset({
    "bootstrap",
    "bootstrap-labels",
    "create",
    "link",
    "relate",
    "transition",
    "comment",
    "close",
    "board",
    "apply-plan",
})

# Matches operational Python invocations targeting legacy direct scripts
# (POSIX/Windows slashes, optional flags like -B / -X utf8, quoted paths,
# <PLUGIN_ROOT> prefixes), without flagging scripts/invoke_astra_portable.py.
STALE_INVOCATION_RE = re.compile(
    r"""(?ix)
    \bpython(?:3(?:\.\d+)?)?
    (?:\s+(?:-[A-Za-z](?:\s+utf-?8)?))*
    \s+["']?
    (?:[^\s"'`]*?[\\/])?
    scripts[\\/]+
    (org_bus|gh_board|rsi_metrics|fractalpus_cli)\.py\b
    """
)

# Extracts inline backtick spans and fenced code blocks.
_FENCED_BLOCK_RE = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")

# Matches `fractalpus [<cmd> [<subcmd>]]` tokens inside code spans/blocks.
_FRACTALPUS_CMD_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\-])fractalpus\s+([a-z][a-z0-9-]*)(?:\s+([a-z][a-z0-9-]*))?"
)


def parse_frontmatter(text: str) -> dict[str, str]:
    """Parse minimal YAML frontmatter supporting plain and folded/block scalars."""
    normalized = text.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        raise ValueError("Missing opening YAML frontmatter delimiter '---'")
    end_idx = normalized.find("\n---", 4)
    if end_idx == -1:
        raise ValueError("Missing closing YAML frontmatter delimiter '---'")
    raw = normalized[4:end_idx]
    data: dict[str, str] = {}
    lines = raw.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        if ":" not in line or line[0].isspace():
            raise ValueError(f"Invalid frontmatter line: {line!r}")
        key, val = line.split(":", 1)
        key = key.strip()
        val = val.strip()
        if val in {">-", ">", "|-", "|"}:
            block_lines: list[str] = []
            i += 1
            while i < len(lines) and (lines[i].startswith("  ") or not lines[i].strip()):
                block_lines.append(lines[i].strip())
                i += 1
            joiner = "\n" if val.startswith("|") else " "
            data[key] = joiner.join(part for part in block_lines if part).strip()
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        data[key] = val
        i += 1
    return data


def find_stale_invocations(text: str) -> list[str]:
    """Return all legacy direct-script Python invocations found in text."""
    return [m.group(0).strip() for m in STALE_INVOCATION_RE.finditer(text)]


def extract_code_segments(text: str) -> list[str]:
    """Return fenced code blocks and inline backtick code spans from Markdown."""
    segments: list[str] = [m.group(1) for m in _FENCED_BLOCK_RE.finditer(text)]
    without_fences = _FENCED_BLOCK_RE.sub("", text)
    segments.extend(m.group(1) for m in _INLINE_CODE_RE.finditer(without_fences))
    return segments


def find_invalid_fractalpus_commands(text: str) -> list[str]:
    """Return any `fractalpus` commands in code spans/blocks not in the verified CLI surface."""
    invalid: list[str] = []
    for seg in extract_code_segments(text):
        for match in _FRACTALPUS_CMD_RE.finditer(seg):
            cmd, sub = match.group(1), match.group(2)
            # Skip non-CLI identifier phrases like `fractalpus preset` arg names when quoted.
            if cmd not in VALID_TOP_LEVEL_COMMANDS:
                invalid.append(f"fractalpus {cmd}")
                continue
            if cmd == "bus" and sub is not None and sub not in VALID_BUS_SUBCOMMANDS:
                invalid.append(f"fractalpus bus {sub}")
            elif cmd == "board" and sub is not None and sub not in VALID_BOARD_SUBCOMMANDS:
                invalid.append(f"fractalpus board {sub}")
    return invalid


def _discover_skill_dirs() -> list[Path]:
    return sorted(
        p for p in SKILLS_DIR.iterdir() if p.is_dir() and not p.name.startswith(".")
    )


def _discover_skill_files() -> list[Path]:
    return sorted(SKILLS_DIR.glob("*/SKILL.md"))


def test_l3_skill_exists_and_documents_modes() -> None:
    l3_skill = SKILLS_DIR / "l3" / "SKILL.md"
    assert l3_skill.is_file(), f"Missing expected L3 skill: {l3_skill}"
    text = l3_skill.read_text(encoding="utf-8")
    fm = parse_frontmatter(text)
    assert fm.get("name") == "l3"
    assert fm.get("description", "").strip() != ""
    assert "fractalpus bus launch-one --level L3" in text
    assert "Mode A" in text
    assert "Mode B" in text
    assert re.search(r"(?i)L4\+?\b.*(?:forbid|ceiling|never|block)", text), (
        "skills/l3/SKILL.md must document the L4+ ceiling/prohibition"
    )


@pytest.mark.parametrize(
    "skill_dir",
    _discover_skill_dirs(),
    ids=lambda p: p.name,
)
def test_all_skills_have_valid_frontmatter(skill_dir: Path) -> None:
    skill_md = skill_dir / "SKILL.md"
    assert skill_md.is_file(), f"Skill directory missing SKILL.md: {skill_dir}"
    fm = parse_frontmatter(skill_md.read_text(encoding="utf-8"))
    assert fm.get("name") == skill_dir.name, (
        f"Frontmatter name {fm.get('name')!r} != dir name {skill_dir.name!r}"
    )
    assert fm.get("description", "").strip() != "", (
        f"Empty description in {skill_md}"
    )


@pytest.mark.parametrize(
    "skill_md",
    _discover_skill_files(),
    ids=lambda p: p.parent.name,
)
def test_no_stale_script_invocations_in_skills(skill_md: Path) -> None:
    text = skill_md.read_text(encoding="utf-8")
    hits = find_stale_invocations(text)
    assert not hits, (
        f"Stale legacy script invocation(s) in {skill_md.relative_to(REPO_ROOT)}: {hits}"
    )


@pytest.mark.parametrize(
    "skill_md",
    _discover_skill_files(),
    ids=lambda p: p.parent.name,
)
def test_skills_fractalpus_cli_commands_are_real(skill_md: Path) -> None:
    text = skill_md.read_text(encoding="utf-8")
    invalid = find_invalid_fractalpus_commands(text)
    assert not invalid, (
        f"Unknown fractalpus CLI command(s) in {skill_md.relative_to(REPO_ROOT)}: {invalid}"
    )


def test_helpers_self_check() -> None:
    # Frontmatter parser: plain scalar + folded block + literal block.
    folded = (
        "---\n"
        "name: demo\n"
        "description: >-\n"
        "  Line one\n"
        "  line two.\n"
        "---\n"
        "# Demo\n"
    )
    assert parse_frontmatter(folded) == {"name": "demo", "description": "Line one line two."}

    literal = "---\nname: lit\ndescription: |\n  Alpha\n  Beta\n---\n"
    assert parse_frontmatter(literal) == {"name": "lit", "description": "Alpha\nBeta"}

    with pytest.raises(ValueError):
        parse_frontmatter("# No frontmatter\n")

    # Stale-invocation regex: positive hits.
    positives = [
        "python -B scripts/org_bus.py status --tree",
        "python scripts/org_bus.py launch-one --level L2",
        "python -B scripts/gh_board.py board",
        "python scripts/gh_board.py transition --issue 1",
        'python -X utf8 "<PLUGIN_ROOT>/scripts/org_bus.py" validate --kind done',
        r'python -B C:\plugin\scripts\org_bus.py retire --archive',
        "python3 -B scripts/rsi_metrics.py --markdown",
        "python scripts/fractalpus_cli.py doctor",
    ]
    for sample in positives:
        assert find_stale_invocations(sample), f"Expected stale match for: {sample}"

    # Stale-invocation regex: negative hits (must NOT false-positive).
    negatives = [
        "python -B scripts/invoke_astra_portable.py --prompt foo",
        "fractalpus bus launch-one --level L3 --role builder --auto-role-layer",
        "fractalpus board board",
        "fractalpus metrics --ops-dir .ops --markdown",
        "Replaces legacy scripts/org_bus.py references in documentation.",
    ]
    for sample in negatives:
        assert not find_stale_invocations(sample), f"Unexpected false positive for: {sample}"

    # CLI checker self-test.
    assert find_invalid_fractalpus_commands(
        "`fractalpus bus launch-one --level L3` and `fractalpus board close`"
    ) == []
    assert find_invalid_fractalpus_commands(
        "`fractalpus bogus` and `fractalpus bus nonexistent` and `fractalpus board nope`"
    ) == [
        "fractalpus bogus",
        "fractalpus bus nonexistent",
        "fractalpus board nope",
    ]


def test_public_hygiene_exits_zero() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", str(REPO_ROOT / "scripts" / "check_public_hygiene.py")],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, (
        f"check_public_hygiene.py failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
