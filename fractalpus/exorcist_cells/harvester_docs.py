"""Instruction document discovery, section splitting, and unit harvesting."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
from pathlib import Path
import subprocess
from typing import Any

from .models import (
    InstructionDocFact,
    _AGENT_INSTRUCTION_BASENAMES_LOWER,
    _BULLET_LINE_RE,
    _FENCE_RE,
    _HRULE_RE,
    _LINE_DIRECTIVE_BASENAMES_LOWER,
    _MARKDOWN_HEADING_RE,
    _README_BASENAMES_LOWER,
    _SKIP_DIR_NAMES,
    _is_skipped_rel_parts,
    _sha256_bytes,
    emit_exorcist_decision_effect,
)


def _classify_instruction_doc(rel_posix: str) -> str | None:
    lower_rel = rel_posix.lower()
    parts = lower_rel.split("/")
    name = parts[-1]

    if name in _AGENT_INSTRUCTION_BASENAMES_LOWER:
        return "agent_instructions"
    if lower_rel == ".github/copilot-instructions.md":
        return "agent_instructions"
    if (
        len(parts) >= 3
        and parts[0] == ".cursor"
        and parts[1] == "rules"
        and (name.endswith(".md") or name.endswith(".mdc"))
    ):
        return "agent_instructions"
    if name in _README_BASENAMES_LOWER:
        return "project_readme"
    if name == "architecture.md":
        return "architecture_doc"
    if parts[0] == "docs" and name.endswith(".md"):
        return "reference_doc"
    if parts[0] == "prompts" and name.endswith(".md"):
        return "prompt_doc"
    if parts[0] == "pcp" and name.endswith(".md"):
        return "prompt_doc"
    if parts[0] == "skills" and name == "skill.md":
        return "agent_instructions"
    if name == "contributing.md":
        return "contributing_doc"
    return None


_COMPOSTABLE_DOC_KINDS: frozenset[str] = frozenset(
    {
        "agent_instructions",
        "prompt_doc",
    }
)


def _is_compostable_rule_doc(rel_posix: str) -> bool:
    """Return True if ``rel_posix`` is an agent rule/instruction/policy doc."""
    return _classify_instruction_doc(rel_posix) in _COMPOSTABLE_DOC_KINDS


def _prune_empty_markdown_headings(lines: list[str]) -> list[str]:
    """Recursively prune empty Markdown headings left behind after distillation."""
    current = list(lines)
    while True:
        headings: list[tuple[int, int]] = []
        in_fence = False
        for idx, ln in enumerate(current):
            stripped = ln.rstrip("\r\n")
            if _FENCE_RE.match(stripped):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            match = _MARKDOWN_HEADING_RE.match(stripped)
            if match:
                headings.append((idx, len(match.group(1))))

        to_remove: set[int] = set()
        for h_pos, (line_idx, level) in enumerate(headings):
            # Always preserve the document's top-level H1 heading (# ...).
            if level == 1 and h_pos == 0:
                continue
            end_idx = len(current)
            for next_line_idx, next_level in headings[h_pos + 1 :]:
                if next_level <= level:
                    end_idx = next_line_idx
                    break
            has_content = False
            for scan_idx in range(line_idx + 1, end_idx):
                s = current[scan_idx].strip()
                if s and not _HRULE_RE.match(s):
                    has_content = True
                    break
            if not has_content:
                to_remove.add(line_idx)

        if not to_remove:
            break
        current = [ln for idx, ln in enumerate(current) if idx not in to_remove]

    cleaned: list[str] = []
    blank_run = 0
    for ln in current:
        if not ln.strip():
            blank_run += 1
            if blank_run <= 1:
                cleaned.append(ln)
        else:
            blank_run = 0
            cleaned.append(ln)
    while cleaned and not cleaned[0].strip():
        cleaned.pop(0)
    while cleaned and not cleaned[-1].strip():
        cleaned.pop()
    return cleaned


def _iter_repo_files(
    repo_root: Path, *, max_files: int | None = None
) -> tuple[list[tuple[Path, str]], bool]:
    """List repo files skipping build/vendor/archive/worktree dirs.

    Prefers ``git ls-files -z`` when inside a git repository so large untracked
    trees (``.ops/``, ``worktrees/``, ``node_modules/``) are never walked.
    Returns ``(files, truncated)``. ``max_files=None`` scans all matching files.
    """
    collected: list[tuple[Path, str]] = []
    truncated = False
    root_resolved = repo_root.resolve()

    if (root_resolved / ".git").exists():
        try:
            proc = subprocess.run(
                ["git", "ls-files", "-z"],
                cwd=str(root_resolved),
                capture_output=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            proc = None
        if proc is not None and proc.returncode == 0:
            entries = sorted(
                raw.decode("utf-8", errors="surrogateescape")
                for raw in proc.stdout.split(b"\x00")
                if raw
            )
            for rel in entries:
                rel_posix = rel.replace("\\", "/")
                rel_parts = tuple(rel_posix.split("/"))
                if any(part in _SKIP_DIR_NAMES for part in rel_parts[:-1]):
                    continue
                if _is_skipped_rel_parts(rel_parts):
                    continue
                fpath = root_resolved / rel_posix
                if not fpath.is_file():
                    continue
                if max_files is not None and len(collected) >= max_files:
                    truncated = True
                    return collected, truncated
                collected.append((fpath, rel_posix))
            return collected, truncated

    for dirpath, dirnames, filenames in os.walk(root_resolved):
        cur_dir = Path(dirpath)
        try:
            rel_dir_parts = cur_dir.relative_to(root_resolved).parts
        except ValueError:
            dirnames[:] = []
            continue

        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in _SKIP_DIR_NAMES:
                continue
            child_parts = rel_dir_parts + (d,)
            if _is_skipped_rel_parts(child_parts):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            fpath = cur_dir / fname
            rel_parts = rel_dir_parts + (fname,)
            if _is_skipped_rel_parts(rel_parts):
                continue
            if not fpath.is_file():
                continue
            if max_files is not None and len(collected) >= max_files:
                truncated = True
                return collected, truncated
            rel = "/".join(rel_parts)
            collected.append((fpath, rel))
    return collected, truncated


def _read_bounded_text(
    path: Path, *, max_chars: int
) -> tuple[str, int, str, bool, int]:
    """Read raw file bytes and return (text, byte_size, sha256, truncated, omitted_chars)."""
    raw_bytes = path.read_bytes()
    byte_size = len(raw_bytes)
    digest = _sha256_bytes(raw_bytes)
    full_text = raw_bytes.decode("utf-8", errors="replace")
    if max_chars > 0 and len(full_text) > max_chars:
        omitted = len(full_text) - max_chars
        return full_text[:max_chars], byte_size, digest, True, omitted
    return full_text, byte_size, digest, False, 0


def _split_markdown_sections(content: str) -> tuple[dict[str, Any], ...]:
    """Split text into 1-based Markdown heading sections, or one whole-file section."""
    lines = content.splitlines()
    if not lines:
        return ()

    headings: list[tuple[int, str]] = []
    in_fence = False
    for idx, line in enumerate(lines, start=1):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _MARKDOWN_HEADING_RE.match(line)
        if match:
            headings.append((idx, match.group(2).strip()))

    if not headings:
        return (
            {
                "heading": "(document)",
                "start_line": 1,
                "end_line": len(lines),
                "text": "\n".join(lines),
            },
        )

    sections: list[dict[str, Any]] = []
    if headings[0][0] > 1:
        end_preamble = headings[0][0] - 1
        preamble_lines = lines[:end_preamble]
        if any(ln.strip() for ln in preamble_lines):
            sections.append(
                {
                    "heading": "(preamble)",
                    "start_line": 1,
                    "end_line": end_preamble,
                    "text": "\n".join(preamble_lines),
                }
            )

    for h_idx, (start_line, heading_text) in enumerate(headings):
        if h_idx + 1 < len(headings):
            end_line = headings[h_idx + 1][0] - 1
        else:
            end_line = len(lines)
        sec_text = "\n".join(lines[start_line - 1 : end_line])
        sections.append(
            {
                "heading": heading_text,
                "start_line": start_line,
                "end_line": end_line,
                "text": sec_text,
            }
        )
    return tuple(sections)


def _extract_doc_units(
    rel_path: str, sections: Sequence[Mapping[str, Any]]
) -> tuple[dict[str, Any], ...]:
    """Harvest EVERY non-empty bullet, numbered item, fenced block, directive line, or paragraph."""
    units: list[dict[str, Any]] = []
    base_lower = rel_path.rsplit("/", 1)[-1].lower()
    line_per_directive = base_lower in _LINE_DIRECTIVE_BASENAMES_LOWER

    def _append_unit(start_ln: int, end_ln: int, buf: list[str], heading: str) -> None:
        text = "\n".join(buf).strip()
        if not text:
            return
        units.append(
            {
                "unit_id": f"{rel_path}:{start_ln}-{end_ln}",
                "path": rel_path,
                "start_line": start_ln,
                "end_line": end_ln,
                "text": text,
                "section": heading,
            }
        )

    for section in sections:
        heading = str(section.get("heading", "(document)"))
        sec_start = int(section.get("start_line", 1))
        sec_lines = str(section.get("text", "")).splitlines()
        body_offset = 0
        if sec_lines and _MARKDOWN_HEADING_RE.match(sec_lines[0]):
            body_offset = 1

        before_count = len(units)
        cur_buf: list[str] = []
        cur_start = 0
        cur_end = 0
        cur_is_bullet = False
        in_fence = False

        def _flush() -> None:
            nonlocal cur_buf, cur_start, cur_end, cur_is_bullet
            if cur_buf:
                _append_unit(cur_start, cur_end, cur_buf, heading)
                cur_buf = []
                cur_start = 0
                cur_end = 0
                cur_is_bullet = False

        for rel_i, line in enumerate(sec_lines[body_offset:]):
            line_no = sec_start + body_offset + rel_i
            stripped = line.strip()

            if _FENCE_RE.match(line):
                if not in_fence:
                    _flush()
                    in_fence = True
                    cur_start = line_no
                    cur_end = line_no
                    cur_buf = [line]
                else:
                    cur_buf.append(line)
                    cur_end = line_no
                    in_fence = False
                    _flush()
                continue

            if in_fence:
                cur_buf.append(line)
                cur_end = line_no
                continue

            if not stripped or _HRULE_RE.match(line):
                _flush()
                continue

            if _BULLET_LINE_RE.match(line):
                _flush()
                cur_start = line_no
                cur_end = line_no
                cur_buf = [line]
                cur_is_bullet = True
                continue

            if cur_buf and cur_is_bullet:
                if line.startswith((" ", "\t")):
                    cur_buf.append(line)
                    cur_end = line_no
                    continue
                _flush()

            if line_per_directive:
                _flush()
                _append_unit(line_no, line_no, [line], heading)
                continue

            if not cur_buf:
                cur_start = line_no
            cur_buf.append(line)
            cur_end = line_no

        _flush()

        # Preserve heading-only sections so even a 1-line `# Never do X` doc is harvested.
        if len(units) == before_count and body_offset == 1 and sec_lines:
            _append_unit(sec_start, sec_start, [sec_lines[0]], heading)

    return tuple(units)


def _harvest_instruction_docs(
    files: Sequence[tuple[Path, str]], *, max_doc_chars: int
) -> tuple[InstructionDocFact, ...]:
    docs: list[InstructionDocFact] = []
    for fpath, rel in files:
        doc_kind = _classify_instruction_doc(rel)
        if doc_kind is None:
            continue
        try:
            content, byte_size, digest, truncated, omitted = _read_bounded_text(
                fpath, max_chars=max_doc_chars
            )
        except OSError:
            continue
        line_count = len(content.splitlines()) if content else 0
        sections = _split_markdown_sections(content)
        if doc_kind == "reference_doc":
            compact_sections = tuple(
                {
                    "heading": s.get("heading", ""),
                    "level": s.get("level", 0),
                    "start_line": s.get("start_line", 1),
                    "end_line": s.get("end_line", 1),
                }
                for s in sections[:20]
            )
            docs.append(
                InstructionDocFact(
                    path=rel,
                    doc_kind=doc_kind,
                    byte_size=byte_size,
                    line_count=line_count,
                    sha256=digest,
                    content="",
                    truncated=truncated,
                    omitted_chars=omitted,
                    sections=compact_sections,
                    units=(),
                )
            )
            continue
        units = _extract_doc_units(rel, sections)
        docs.append(
            InstructionDocFact(
                path=rel,
                doc_kind=doc_kind,
                byte_size=byte_size,
                line_count=line_count,
                sha256=digest,
                content=content,
                truncated=truncated,
                omitted_chars=omitted,
                sections=sections,
                units=units,
            )
        )
    docs.sort(key=lambda d: d.path)
    unit_count = sum(len(d.units) for d in docs)
    emit_exorcist_decision_effect(
        organ_id="fractalpus.exorcist_cells.harvester_docs",
        action="harvest_instruction_docs",
        consumer_id="exorcist.evidence_packet_consumer",
        activation_mechanism=(
            "fractalpus.exorcist_cells.harvester_docs:_harvest_instruction_docs"
        ),
        before=f"files:{len(files)}:instruction_docs=0",
        after=f"files:{len(files)}:instruction_docs={len(docs)},units={unit_count}",
        receipt_id=f"instruction_docs:count={len(docs)}:units={unit_count}",
        effective=bool(docs),
        detail={
            "file_count": len(files),
            "doc_count": len(docs),
            "unit_count": unit_count,
        },
    )
    return tuple(docs)
