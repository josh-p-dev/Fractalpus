"""Code-generates-prose skill manifest renderer for living documentation.

Dynamically discovers ``skills/*/SKILL.md`` and renders deterministic,
autogen-fenced blocks for ``llms.txt`` and ``docs/AGENT-SETUP.md`` so that
zero hardcoded skill lists are required.
"""

from __future__ import annotations

import argparse
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from fractalpus.docs_sync.s0_facts import REMEDIATION_COMMAND, _make_mismatch

SKILL_MANIFEST_START = "<!-- FRACTALPUS:AUTOGEN:SKILL_MANIFEST:START -->"
SKILL_MANIFEST_END = "<!-- FRACTALPUS:AUTOGEN:SKILL_MANIFEST:END -->"

DEFAULT_TARGETS: tuple[str, ...] = ("llms.txt", "docs/AGENT-SETUP.md")


def _strip_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1].strip()
    return value


def _parse_frontmatter(text: str) -> dict[str, str]:
    """Parse minimal YAML-like frontmatter (``name``, ``description``) via stdlib."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}

    fm_lines = lines[1:end_idx]
    out: dict[str, str] = {}
    i = 0
    while i < len(fm_lines):
        raw = fm_lines[i]
        if not raw.strip() or raw.lstrip().startswith("#"):
            i += 1
            continue
        if ":" not in raw or raw[0].isspace():
            i += 1
            continue
        key, rest = raw.split(":", 1)
        key = key.strip()
        val = rest.strip()
        if val in {">", "|", ">-", "|-"}:
            collected: list[str] = []
            i += 1
            while i < len(fm_lines):
                nxt = fm_lines[i]
                if nxt.strip() == "" or nxt[0].isspace():
                    collected.append(nxt.strip())
                    i += 1
                else:
                    break
            out[key] = _strip_quotes(" ".join(part for part in collected if part))
            continue
        out[key] = _strip_quotes(val)
        i += 1
    return out


def _compact_description(desc: str, *, max_len: int = 140) -> str:
    cleaned = re.sub(r"\s+", " ", desc).strip().replace("|", "\\|")
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1].rstrip() + "…"


def discover_skill_manifest(repo_root: Path) -> list[dict[str, str]]:
    """Discover all ``skills/*/SKILL.md`` entries sorted by directory name."""
    skills_dir = Path(repo_root) / "skills"
    if not skills_dir.is_dir():
        return []
    entries: list[dict[str, str]] = []
    for skill_md in sorted(skills_dir.glob("*/SKILL.md"), key=lambda p: p.parent.name):
        if not skill_md.is_file():
            continue
        skill_id = skill_md.parent.name
        try:
            text = skill_md.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            text = ""
        fm = _parse_frontmatter(text)
        name = fm.get("name") or skill_id
        description = _compact_description(fm.get("description") or "")
        entries.append(
            {
                "id": skill_id,
                "name": name,
                "description": description,
                "rel_path": f"skills/{skill_id}/SKILL.md",
            }
        )
    return entries


def _target_format(rel_path: str) -> str:
    norm = rel_path.replace("\\", "/").lower()
    if norm.endswith("agent-setup.md"):
        return "agent_setup"
    return "llms"


def render_skill_manifest_block(
    skills: list[dict[str, str]],
    *,
    fmt: str = "llms",
) -> str:
    """Render deterministic autogen-fenced markdown block for the skill manifest."""
    count = len(skills)
    lines: list[str] = [SKILL_MANIFEST_START]
    if fmt == "agent_setup":
        lines.append(f"Auto-discovered **{count}** bundled skills from `skills/*/SKILL.md`:")
        lines.append("")
        lines.append("| Skill | Spec | Description |")
        lines.append("| :--- | :--- | :--- |")
        for item in skills:
            sid = item["id"]
            rel = item["rel_path"]
            desc = item["description"] or sid
            lines.append(f"| `{sid}` | [`{rel}`](../{rel}) | {desc} |")
    else:
        lines.append(f"Auto-discovered **{count}** bundled skills (`skills/*/SKILL.md`):")
        lines.append("")
        for item in skills:
            sid = item["id"]
            desc = item["description"]
            if desc:
                lines.append(f"- `{sid}` — {desc}")
            else:
                lines.append(f"- `{sid}`")
    lines.append(SKILL_MANIFEST_END)
    return "\n".join(lines)


def _skill_regex(skill_id: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(skill_id)}(?![A-Za-z0-9_-])")


def _replace_or_insert_block(text: str, block: str) -> tuple[str, int]:
    """Replace existing fenced block, or append cleanly if markers are absent."""
    start_idx = text.find(SKILL_MANIFEST_START)
    end_idx = text.find(SKILL_MANIFEST_END)
    if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
        line_no = text[:start_idx].count("\n") + 1
        end_after = end_idx + len(SKILL_MANIFEST_END)
        return text[:start_idx] + block + text[end_after:], line_no
    sep = "\n\n" if text and not text.endswith("\n\n") else ""
    if text.endswith("\n") and not text.endswith("\n\n"):
        sep = "\n"
    line_no = text.count("\n") + 1
    return text + sep + block + "\n", line_no


def _atomic_write_text(path: Path, content: str) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def sync_skill_manifest_docs(
    repo_root: Path | str,
    *,
    write: bool = False,
    targets: tuple[str, ...] = DEFAULT_TARGETS,
) -> dict[str, Any]:
    """Check or atomically update skill manifest blocks in target docs."""
    root = Path(repo_root).resolve()
    skills = discover_skill_manifest(root)
    if not skills:
        return {
            "ok": True,
            "skills_discovered": 0,
            "updated_files": [],
            "mismatches": [],
            "checked_files": [],
        }

    updated_files: list[str] = []
    mismatches: list[dict[str, Any]] = []
    checked_files: list[str] = []

    for rel_target in targets:
        doc_path = root / rel_target
        if not doc_path.is_file():
            continue
        checked_files.append(rel_target)
        original = doc_path.read_text(encoding="utf-8")
        has_markers = (
            SKILL_MANIFEST_START in original
            and SKILL_MANIFEST_END in original
            and original.find(SKILL_MANIFEST_END) > original.find(SKILL_MANIFEST_START)
        )
        fmt = _target_format(rel_target)
        expected_block = render_skill_manifest_block(skills, fmt=fmt)
        new_text, line_no = _replace_or_insert_block(original, expected_block)

        missing_skills = [
            item["id"]
            for item in skills
            if not _skill_regex(item["id"]).search(original)
        ]
        block_drifted = new_text != original

        if block_drifted or missing_skills:
            if write:
                if block_drifted and has_markers:
                    _atomic_write_text(doc_path, new_text)
                    updated_files.append(rel_target)
            elif has_markers:
                found_detail = (
                    f"missing {len(missing_skills)} skill(s): {missing_skills[:5]}"
                    if missing_skills
                    else "skill manifest autogen block drifted"
                )
                mismatches.append(
                    _make_mismatch(
                        rel_target,
                        "skill_manifest_drift",
                        line_no,
                        found_detail,
                        f"autogen skill manifest block ({len(skills)} skills)",
                        f"Run {REMEDIATION_COMMAND} or python -m fractalpus.docs_sync.skill_manifest_renderer --write",
                    )
                )

    return {
        "ok": len(mismatches) == 0,
        "skills_discovered": len(skills),
        "updated_files": updated_files,
        "mismatches": mismatches,
        "checked_files": checked_files,
    }


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render code-generated skill manifest into docs.")
    parser.add_argument("--repo", default=".", help="Repository root path.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--write", action="store_true", help="Atomically update target docs.")
    group.add_argument("--check", action="store_true", help="Check target docs without modifying.")
    args = parser.parse_args(argv)
    res = sync_skill_manifest_docs(args.repo, write=bool(args.write))
    print(
        f"skill_manifest ok={res['ok']} skills={res['skills_discovered']} "
        f"checked={res['checked_files']} updated={res['updated_files']} "
        f"mismatches={len(res['mismatches'])}"
    )
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(_main())
